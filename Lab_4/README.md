# Lab 4 – HTTP API i stan w DynamoDB

HTTP API z funkcją Lambda, która przyjmuje zlecenie płatności, zapisuje szkic w DynamoDB (stan `DRAFT`) i pozwala go odczytać po ID. Wariant projektu: **symulowane płatności**.

## Architektura

```
curl ──► HTTP API (API Gateway) ──► Lambda tadeusz-cc-api ──► DynamoDB tadeusz-cc-requests
                                          │
                                          └──► CloudWatch Logs /aws/lambda/tadeusz-cc-api
```

## Zasoby AWS

| Zasób | Nazwa / wartość |
|---|---|
| Region | `eu-north-1` |
| Tabela DynamoDB | `tadeusz-cc-requests` – klucz partycji `requestId` (String), tryb on-demand |
| Rola wykonawcza | `tadeusz-cc-api-lambda-role` – polityka inline `api-table-and-logs` ([plik](policy-api-table-and-logs.json)) |
| Funkcja Lambda | `tadeusz-cc-api` – Python 3.14, handler `handler.lambda_handler` |
| Zmienne środowiskowe | `TABLE_NAME=tadeusz-cc-requests`, `API_VERSION=1.0` |
| HTTP API | `tadeusz-cc-http-api`, etap `$default` z auto-deploy |
| Adres API | `https://pkeozn2w78.execute-api.eu-north-1.amazonaws.com` |
| Autoryzacja | brak (trasy publiczne) |
| Logi | `/aws/lambda/tadeusz-cc-api` |

Rola ma tylko `dynamodb:GetItem` i `dynamodb:PutItem` na tej jednej tabeli oraz zapis logów do jednej grupy. W pliku polityki numer konta jest zastąpiony `<ACCOUNT_ID>`.

## Kontrakt API

### `POST /requests`

Ciało żądania:

```json
{
  "requestId": "e419ec33-a0d1-402b-ab7a-0d87885f3ed2",
  "scenario": "normal",
  "payload": {
    "amountMinor": 10000,
    "currency": "PLN"
  }
}
```

| Pole | Reguła |
|---|---|
| `requestId` | UUID w postaci kanonicznej (małe litery, z myślnikami) |
| `scenario` | `normal` albo `transient_once` |
| `payload.amountMinor` | dodatnia liczba całkowita (kwota w groszach/centach); `true`, `100.0` i liczby ≤ 0 są odrzucane |
| `payload.currency` | dokładnie 3 wielkie litery ASCII (`A–Z`) |

Inne pola niż wymienione (na górze i w `payload`) są odrzucane.

| Sytuacja | Kod | Odpowiedź |
|---|---|---|
| Nowe poprawne zlecenie | `201` | stan zlecenia + nagłówek `Location: /requests/{id}` |
| To samo ID i te same dane | `200` | stan istniejącego szkicu, nic nie jest zapisywane drugi raz |
| To samo ID, inne dane | `409` | błąd `CONFLICT`, zapisany szkic zostaje bez zmian |
| Zły JSON albo wartość spoza kontraktu | `400` | błąd `INVALID_JSON` / `INVALID_REQUEST`, nic nie jest zapisywane |

Dane są porównywane po wartościach pól, a nie po tekście JSON – kolejność kluczy nie ma znaczenia. Zapis jest warunkowy (`attribute_not_exists(requestId)`), więc z dwóch równoczesnych żądań z tym samym ID zapisze się tylko jedno.

### `GET /requests/{id}`

| Sytuacja | Kod | Odpowiedź |
|---|---|---|
| Zlecenie istnieje | `200` | stan zlecenia |
| Brak zlecenia o tym ID | `404` | błąd `NOT_FOUND` |
| `id` nie jest UUID | `400` | błąd `INVALID_ID` |

Odczyt jest silnie spójny (`ConsistentRead=True`), więc `GET` zaraz po `POST` widzi zapisany szkic.

### Odpowiedź ze stanem zlecenia

```json
{
  "requestId": "e419ec33-a0d1-402b-ab7a-0d87885f3ed2",
  "status": "DRAFT",
  "apiVersion": "1.0"
}
```

Przy stanie `COMPLETED` (od kolejnych labów) dochodzi pole `result` z `decision` i `reason`.

### `apiVersion`

Typ: **string**. Przykład: `"1.0"`. Wartość pochodzi ze zmiennej środowiskowej `API_VERSION` funkcji Lambda.

### Odpowiedź błędu

```json
{
  "error": "CONFLICT",
  "message": "to samo requestId z innymi danymi; zapisany szkic nie został zmieniony"
}
```

| Kod `error` | HTTP | Kiedy |
|---|---|---|
| `INVALID_JSON` | 400 | ciało nie jest poprawnym JSON-em |
| `INVALID_REQUEST` | 400 | dane spoza kontraktu (pole `message` mówi, które) |
| `INVALID_ID` | 400 | `id` w adresie `GET` nie jest UUID |
| `NOT_FOUND` | 404 | brak zlecenia o tym ID |
| `CONFLICT` | 409 | to samo ID z innymi danymi |
| `INTERNAL_ERROR` | 500 | błąd po stronie AWS (np. brak uprawnień) |

Odpowiedź z polami `error` i `message` zawsze pochodzi z mojej Lambdy. Sam `{"message":"Not Found"}` albo `{"message":"Internal Server Error"}` pochodzi z API Gateway (żądanie nie trafiło w trasę albo Lambda nie dała się wywołać).

### Kody `reason` (propozycja na kolejne laby)

| Decyzja | `reason` | Znaczenie |
|---|---|---|
| `APPROVED` | `WITHIN_LIMIT` | waluta obsługiwana, kwota w limicie |
| `DECLINED` | `OVER_LIMIT` | kwota powyżej limitu dla waluty |
| `DECLINED` | `UNSUPPORTED_CURRENCY` | waluta spoza listy |

## Wywołanie

```bash
API="https://pkeozn2w78.execute-api.eu-north-1.amazonaws.com"
ID=$(python3 -c 'import uuid; print(uuid.uuid4())')

# zapis szkicu
curl -i -X POST "$API/requests" -H 'Content-Type: application/json' \
  -d "{\"requestId\":\"$ID\",\"scenario\":\"normal\",\"payload\":{\"amountMinor\":10000,\"currency\":\"PLN\"}}"

# odczyt
curl -i "$API/requests/$ID"
```

Na kolejny etap wystarczy to samo żądanie z nowym `ID`.

## Logi

Każde wywołanie zapisuje jedną linię JSON z polami `requestId`, `stage` (`post` / `get`) i `result` (`created`, `found`, `not_found`, `duplicate_same_data`, `conflict_different_data`, `rejected`). Wyszukiwanie po ID:

```bash
aws logs filter-log-events --log-group-name /aws/lambda/tadeusz-cc-api \
  --filter-pattern "\"$ID\"" --query 'events[].message' --output text
```

## Pliki

```
Lab_4/
├── README.md                       ten plik
├── handler.py                      kod Lambdy
├── policy-api-table-and-logs.json  polityka roli wykonawczej
└── dowody/
    ├── 04-api-dynamodb.md          sprawozdanie
    ├── proby-lab4.txt              zapis prób HTTP
    └── log-lab4.txt                fragment logu z CloudWatch
```
