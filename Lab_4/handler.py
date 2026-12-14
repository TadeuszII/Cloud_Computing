import base64
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

## Nazwa tabeli DynamoDB ze zleceniami, ustawiona w zmiennych środowiskowych Lambdy
TABLE_NAME = os.environ["TABLE_NAME"]
## Wersja API zwracana w odpowiedziach jako tekst, np. "1.0"
API_VERSION = os.environ.get("API_VERSION", "1.0")
## Dozwolone wartości pola scenario według kontraktu
SCENARIOS = {"normal", "transient_once"}
## Dozwolone pola na najwyższym poziomie ciała POST
TOP_FIELDS = {"requestId", "scenario", "payload"}
## Dozwolone pola obiektu payload w wariancie płatności
PAYLOAD_FIELDS = {"amountMinor", "currency"}
## Wzorzec waluty: dokładnie 3 wielkie litery ASCII (A–Z)
CURRENCY_PATTERN = re.compile(r"[A-Z]{3}")

## Obiekt tabeli tworzony raz na środowisko wykonawcze i używany przez kolejne wywołania
table = boto3.resource("dynamodb").Table(TABLE_NAME)
## Logger Lambdy; wszystko, co zapisze, trafia do CloudWatch Logs
logger = logging.getLogger()
logger.setLevel(logging.INFO)


#### Zapisuje jeden wpis do CloudWatch Logs w formacie JSON.
#### Needs: request_id — ID zlecenia albo None, gdy go nie znam; stage — etap obsługi, np. "post";
#### result — wynik etapu, np. "created"; extra — dodatkowe pola do wpisu.
#### Składa słownik z polami requestId, stage, result i extra, zamienia go na jedną linię JSON
#### i wypisuje przez logger na poziomie INFO.
#### Returns nothing.
def log_event(request_id, stage, result, **extra):
    ## Treść wpisu do logu
    entry = {"requestId": request_id, "stage": stage, "result": result, **extra}
    logger.info(json.dumps(entry, ensure_ascii=False))


#### Buduje odpowiedź HTTP w formacie, którego oczekuje API Gateway (payload 2.0).
#### Needs: status — kod HTTP; body — słownik z treścią odpowiedzi; headers — dodatkowe nagłówki albo None.
#### Zamienia body na tekst JSON i dokleja nagłówek Content-Type: application/json.
#### Returns słownik z kluczami statusCode, headers i body.
def respond(status, body, headers=None):
    ## Nagłówki odpowiedzi; Content-Type jest zawsze
    all_headers = {"Content-Type": "application/json"}
    ### Jeśli podano dodatkowe nagłówki, dopisuje je do odpowiedzi
    if headers:
        all_headers.update(headers)
    return {"statusCode": status, "headers": all_headers, "body": json.dumps(body, ensure_ascii=False)}


#### Buduje odpowiedź błędu z kodem i krótkim opisem.
#### Needs: status — kod HTTP (400, 404, 409, 500); code — stały kod błędu; message — opis dla człowieka.
#### Wkłada kod i opis do słownika i przekazuje go do respond().
#### Returns odpowiedź HTTP z ciałem {"error": code, "message": message}.
def error(status, code, message):
    return respond(status, {"error": code, "message": message})


#### Sprawdza, czy tekst jest identyfikatorem UUID w postaci kanonicznej.
#### Needs: value — dowolna wartość z żądania.
#### Odrzuca wszystko, co nie jest tekstem. Tekst parsuje przez uuid.UUID i porównuje z jego
#### kanoniczną postacią (małe litery, myślniki), żeby to samo ID miało zawsze jeden zapis w tabeli.
#### Returns True dla poprawnego UUID w postaci kanonicznej, False w każdym innym przypadku.
def is_uuid(value):
    ### Jeśli wartość nie jest tekstem, nie może być UUID
    if not isinstance(value, str):
        return False
    ### Próbuje sparsować tekst jako UUID
    try:
        ## Sparsowany identyfikator
        parsed = uuid.UUID(value)
    ### Przy złym formacie uuid.UUID zgłasza ValueError, więc wartość jest niepoprawna
    except ValueError:
        return False
    return str(parsed) == value


#### Sprawdza ciało żądania POST według kontraktu wariantu płatności.
#### Needs: body — obiekt odczytany z JSON-a (dowolnego typu).
#### Kolejno sprawdza: obiekt na górze, brak nadmiarowych pól, requestId jako UUID, scenario z listy,
#### payload jako obiekt z dokładnie dwoma polami, amountMinor jako dodatnią liczbę całkowitą
#### (bool i liczby z kropką odpadają) oraz currency jako 3 wielkie litery ASCII.
#### Returns parę (zlecenie, None) z oczyszczonym słownikiem przy poprawnych danych
#### albo (None, opis) z opisem pierwszego błędu.
def validate(body):
    ### Jeśli na górze nie ma obiektu JSON, dalsze sprawdzanie nie ma sensu
    if not isinstance(body, dict):
        return None, "ciało musi być obiektem JSON"
    ### Jeśli brakuje pól albo są pola spoza kontraktu, zlecenie jest odrzucane
    if set(body) != TOP_FIELDS:
        return None, "wymagane są dokładnie pola requestId, scenario, payload"
    ### Jeśli requestId nie jest UUID w postaci kanonicznej, zlecenie jest odrzucane
    if not is_uuid(body["requestId"]):
        return None, "requestId musi być UUID (małe litery, z myślnikami)"
    ### Jeśli scenario nie należy do dozwolonych wartości, zlecenie jest odrzucane
    if body["scenario"] not in SCENARIOS:
        return None, "scenario musi być normal albo transient_once"

    ## Obiekt payload z danymi płatności
    payload = body["payload"]
    ### Jeśli payload nie jest obiektem z dokładnie dwoma polami, zlecenie jest odrzucane
    if not isinstance(payload, dict) or set(payload) != PAYLOAD_FIELDS:
        return None, "payload musi mieć dokładnie pola amountMinor i currency"

    ## Kwota w groszach/centach
    amount = payload["amountMinor"]
    # bool w Pythonie dziedziczy po int, więc True/False odrzucam osobno
    ### Jeśli kwota nie jest dodatnią liczbą całkowitą, zlecenie jest odrzucane
    if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
        return None, "amountMinor musi być dodatnią liczbą całkowitą"

    ## Kod waluty
    currency = payload["currency"]
    ### Jeśli waluta nie jest tekstem z 3 wielkich liter ASCII, zlecenie jest odrzucane
    if not isinstance(currency, str) or not CURRENCY_PATTERN.fullmatch(currency):
        return None, "currency musi mieć 3 wielkie litery A-Z"

    ## Oczyszczone zlecenie: tylko pola z kontraktu, w znanych typach
    request = {
        "requestId": body["requestId"],
        "scenario": body["scenario"],
        "payload": {"amountMinor": amount, "currency": currency},
    }
    return request, None


#### Wyciąga z rekordu DynamoDB dane, które klient przysłał, do porównania z nowym żądaniem.
#### Needs: item — rekord odczytany z tabeli (liczby przychodzą jako Decimal).
#### Zamienia amountMinor z Decimal na int i składa słownik z polami scenario i payload.
#### Porównanie słowników w Pythonie nie zależy od kolejności kluczy, więc porównuję wartości, a nie tekst JSON.
#### Returns słownik {"scenario": ..., "payload": {"amountMinor": int, "currency": str}}.
def stored_data(item):
    return {
        "scenario": item["scenario"],
        "payload": {
            "amountMinor": int(item["payload"]["amountMinor"]),
            "currency": item["payload"]["currency"],
        },
    }


#### Buduje treść odpowiedzi o stanie zlecenia według kontraktu.
#### Needs: item — rekord z tabeli z polami requestId i status (opcjonalnie result).
#### Wkłada requestId, status i apiVersion; pole result dokłada tylko przy stanie COMPLETED.
#### Returns słownik z treścią odpowiedzi.
def status_body(item):
    ## Treść odpowiedzi o stanie
    body = {"requestId": item["requestId"], "status": item["status"], "apiVersion": API_VERSION}
    ### Jeśli zlecenie jest zakończone, dokłada wynik z decyzją i powodem
    if item["status"] == "COMPLETED" and "result" in item:
        body["result"] = item["result"]
    return body


#### Obsługuje POST /requests: waliduje zlecenie i zapisuje szkic DRAFT.
#### Needs: event — zdarzenie z API Gateway (payload 2.0) z ciałem JSON; tabela TABLE_NAME.
#### Dekoduje ciało (także z base64), parsuje JSON i waliduje go. Poprawne zlecenie zapisuje
#### warunkowo (attribute_not_exists), więc z dwóch równoczesnych żądań z tym samym ID wygrywa jedno.
#### Gdy rekord już istnieje, czyta go silnie spójnie i porównuje dane po wartościach.
#### Każdy wynik zapisuje do logu.
#### Returns 201 dla nowego szkicu, 200 dla powtórki z tymi samymi danymi,
#### 409 dla innych danych pod tym samym ID, 400 dla złego JSON-a lub danych spoza kontraktu.
def handle_post(event):
    ## Surowe ciało żądania jako tekst
    raw = event.get("body") or ""
    ### Jeśli API Gateway przysłał ciało w base64, dekoduje je do tekstu
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")

    ### Próbuje sparsować ciało jako JSON
    try:
        ## Ciało żądania jako obiekt Pythona
        body = json.loads(raw)
    ### Przy błędzie składni JSON zwraca 400 i niczego nie zapisuje
    except ValueError:
        log_event(None, "post", "rejected", reason="invalid_json")
        return error(400, "INVALID_JSON", "ciało żądania nie jest poprawnym JSON-em")

    request, problem = validate(body)
    ### Jeśli walidacja znalazła błąd, zwraca 400 i niczego nie zapisuje
    if problem:
        ## ID z żądania do logu, o ile w ogóle jest tekstem
        given_id = body.get("requestId") if isinstance(body, dict) and isinstance(body.get("requestId"), str) else None
        log_event(given_id, "post", "rejected", reason=problem)
        return error(400, "INVALID_REQUEST", problem)

    ## ID zlecenia po walidacji
    request_id = request["requestId"]
    ## Adres, pod którym klient odczyta stan zlecenia
    location = f"/requests/{request_id}"
    ## Nowy rekord: dane klienta, stan DRAFT i czas utworzenia w UTC
    item = {**request, "status": "DRAFT", "createdAt": datetime.now(timezone.utc).isoformat()}

    ### Próbuje zapisać rekord tylko wtedy, gdy pod tym kluczem nic jeszcze nie ma
    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(requestId)")
    ### Gdy warunek nie przeszedł, rekord już istnieje i trzeba porównać dane
    except ClientError as exc:
        ### Jeśli to inny błąd niż niespełniony warunek, przekazuje go dalej do obsługi 500
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        ## Istniejący rekord odczytany silnie spójnie
        existing = table.get_item(Key={"requestId": request_id}, ConsistentRead=True)["Item"]
        ### Jeśli dane są takie same, to powtórka: zostaje jeden szkic i wraca 200
        if stored_data(existing) == {"scenario": request["scenario"], "payload": request["payload"]}:
            log_event(request_id, "post", "duplicate_same_data", status=existing["status"])
            return respond(200, status_body(existing), {"Location": location})
        ### W przeciwnym razie to samo ID z innymi danymi: 409, stary rekord zostaje bez zmian
        else:
            log_event(request_id, "post", "conflict_different_data")
            return error(409, "CONFLICT", "to samo requestId z innymi danymi; zapisany szkic nie został zmieniony")

    log_event(request_id, "post", "created", status="DRAFT")
    return respond(201, status_body(item), {"Location": location})


#### Obsługuje GET /requests/{id}: zwraca stan zlecenia.
#### Needs: event — zdarzenie z API Gateway z parametrem ścieżki id; tabela TABLE_NAME.
#### Sprawdza, czy id jest UUID, potem czyta rekord z ConsistentRead=True, żeby widzieć zapis
#### wykonany chwilę wcześniej. Wynik zapisuje do logu.
#### Returns 200 z requestId, status i apiVersion; 404 gdy rekordu nie ma; 400 gdy id nie jest UUID.
def handle_get(event):
    ## Identyfikator z adresu /requests/{id}
    request_id = (event.get("pathParameters") or {}).get("id")
    ### Jeśli id nie jest UUID, zwraca 400 bez zaglądania do tabeli
    if not is_uuid(request_id):
        log_event(request_id, "get", "rejected", reason="invalid_id")
        return error(400, "INVALID_ID", "id musi być UUID (małe litery, z myślnikami)")

    ## Rekord z tabeli albo None, gdy go nie ma
    item = table.get_item(Key={"requestId": request_id}, ConsistentRead=True).get("Item")
    ### Jeśli rekordu nie ma, zwraca 404
    if item is None:
        log_event(request_id, "get", "not_found")
        return error(404, "NOT_FOUND", "nie ma zlecenia o tym requestId")

    log_event(request_id, "get", "found", status=item["status"])
    return respond(200, status_body(item))


#### Punkt wejścia Lambdy: kieruje żądanie z API Gateway do właściwej obsługi.
#### Needs: event — zdarzenie HTTP API (payload 2.0) z polem routeKey; context — kontekst Lambdy (nieużywany).
#### Wybiera obsługę po routeKey. Nieoczekiwany błąd AWS zapisuje do logu i zamienia na 500,
#### żeby klient dostał JSON, a nie surowy błąd.
#### Returns odpowiedź HTTP jako słownik dla API Gateway.
def lambda_handler(event, context):
    ## Trasa w postaci "METODA /ścieżka", np. "POST /requests"
    route = event.get("routeKey")
    ### Chroni obsługę tras przed nieoczekiwanymi błędami DynamoDB
    try:
        ### Jeśli to trasa zapisu, obsługuje POST
        if route == "POST /requests":
            return handle_post(event)
        ### Jeśli to trasa odczytu, obsługuje GET
        elif route == "GET /requests/{id}":
            return handle_get(event)
        ### Każda inna trasa nie jest obsługiwana przez tę funkcję
        else:
            log_event(None, "route", "unknown", route=route)
            return error(404, "UNKNOWN_ROUTE", f"nieobsługiwana trasa: {route}")
    ### Przy błędzie AWS (np. brak uprawnień, zła tabela) zapisuje go i zwraca 500
    except ClientError as exc:
        log_event(None, "error", "aws_error", code=exc.response["Error"]["Code"], route=route)
        return error(500, "INTERNAL_ERROR", "błąd po stronie serwera")
