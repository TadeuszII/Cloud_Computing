# Lab 3 — IAM i prywatne dane w S3

Wariant: **symulowane płatności** (`amountMinor` + `currency` → `APPROVED` / `DECLINED`).

Cel: wrzucić próbkę danych do prywatnego S3 i pokazać, że rola z ograniczonym dostępem pobierze swój plik, a plik spoza swojego prefiksu dostanie `AccessDenied`.

Numer konta AWS w dowodach jest zamaskowany jako `XXXXXXXXXXXX`.

---

## 1. Zasoby

| Zasób | Nazwa |
| :--- | :--- |
| Region | `eu-north-1` (Sztokholm) |
| Prefiks nazw | `tadeusz-cc` |
| Bucket S3 | `tadeusz-cc-platnosci-7f3a` |
| Plik z próbką | `student-tadeusz/input/platnosci.csv` |
| Plik kontrolny | `kontrola/kontrolny.csv` |
| Tożsamość przygotowująca | rola `AccountFullAccessRole` (moje logowanie do konsoli) |
| Rola czytelnika | `tadeusz-cc-s3-reader` |
| Polityka roli czytelnika | `read-own-input-prefix` (inline) |

---

## 2. Co zrobiłem krok po kroku

### Krok 1 — Sprawdziłem, kim jestem na koncie

W CloudShell:

```bash
aws sts get-caller-identity --query Arn --output text
aws iam get-role --role-name AccountFullAccessRole --query Role.Arn --output text
```

```text
arn:aws:sts::XXXXXXXXXXXX:assumed-role/AccountFullAccessRole/...
arn:aws:iam::XXXXXXXXXXXX:role/managed/AccountFullAccessRole
```

Do konsoli loguję się przez rolę `AccountFullAccessRole`, a nie jako root. Ta rola była moją tożsamością do przygotowania danych.

### Krok 2 — Utworzyłem prywatny bucket

S3 → General purpose buckets → Create bucket:

- Bucket type: General purpose
- Bucket namespace: Global
- Object Ownership: ACLs disabled
- **Block all public access: włączone**
- Versioning: wyłączone
- Encryption: SSE-S3

Po utworzeniu sprawdziłem w zakładce Permissions, że Block public access jest **On**.

![Block Public Access](img/01-block-public-access.png)

### Krok 3 — Wgrałem dwa pliki pod różne prefiksy

- `student-tadeusz/input/platnosci.csv` — próbka płatności, nagłówek + 12 rekordów,
- `kontrola/kontrolny.csv` — plik kontrolny poza zakresem roli.

Pliki są też w repo w folderze `data/`.

### Krok 4 — Utworzyłem rolę czytelnika

IAM → Roles → Create role → Custom trust policy.

Trust policy (kto może założyć rolę) — tylko moja rola logowania:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": { "AWS": "arn:aws:iam::<ACCOUNT_ID>:role/managed/AccountFullAccessRole" },
      "Action": "sts:AssumeRole"
    }
  ]
}
```

Polityka uprawnień (co rola może robić) — tylko pobranie obiektu z mojego prefiksu:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadOwnInputPrefix",
      "Effect": "Allow",
      "Action": "s3:GetObject",
      "Resource": "arn:aws:s3:::tadeusz-cc-platnosci-7f3a/student-tadeusz/input/*"
    }
  ]
}
```

Nie dodałem `s3:ListBucket`. Rola nie musi szukać pliku, bo zna jego klucz. Mniej uprawnień = mniej ryzyka.

Konsola pokazała politykę jako: S3, **Limited: Read**, zasób `student-tadeusz/input/*`.

### Krok 5 — Test w CloudShell

Najpierw jako `AccountFullAccessRole` sprawdziłem, że plik kontrolny naprawdę istnieje:

```bash
aws s3api head-object --bucket "$BUCKET" --key kontrola/kontrolny.csv --query '{Rozmiar:ContentLength,Zmieniony:LastModified}'
```

```text
{
    "Rozmiar": 76,
    "Zmieniony": "2026-11-30T23:07:49+00:00"
}
```

Potem założyłem rolę czytelnika (`aws sts assume-role`) i zrobiłem obie próby tą samą rolą:

```text
$ aws sts get-caller-identity --query Arn --output text
arn:aws:sts::XXXXXXXXXXXX:assumed-role/tadeusz-cc-s3-reader/lab3-test

$ aws s3api get-object --bucket "$BUCKET" --key student-tadeusz/input/platnosci.csv platnosci.csv --query '{Rozmiar:ContentLength,Typ:ContentType}'
{
    "Rozmiar": 414,
    "Typ": "text/csv"
}
$ wc -l platnosci.csv
13 platnosci.csv
$ head -3 platnosci.csv
caseId,group,scenario,amountMinor,currency
P01,standard,normal,1500,PLN
P02,standard,normal,3000,PLN

$ aws s3api get-object --bucket "$BUCKET" --key kontrola/kontrolny.csv kontrolny.csv
aws: [ERROR]: An error occurred (AccessDenied) when calling the GetObject operation:
User: arn:aws:sts::XXXXXXXXXXXX:assumed-role/tadeusz-cc-s3-reader/lab3-test is not authorized
to perform: s3:GetObject on resource: "arn:aws:s3:::tadeusz-cc-platnosci-7f3a/kontrola/kontrolny.csv"
because no identity-based policy allows the s3:GetObject action
```

![Test w CloudShell](img/03-cloudshell-test.png)

Na koniec wróciłem do swojej sesji (`unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN`).

---

## 3. Wynik

**Obie próby wykonano rolą `tadeusz-cc-s3-reader` (sesja `lab3-test`), co potwierdza `get-caller-identity`. Rola ma `s3:GetObject` tylko na prefiksie `student-tadeusz/input/`. Plik kontrolny leży pod `kontrola/`, poza zakresem polityki, więc odczyt kończy się `AccessDenied`.**

| Próba | Wynik |
| :--- | :--- |
| Własny plik (`student-tadeusz/input/`) | pobrany, 13 linii (nagłówek + 12 rekordów) |
| Plik kontrolny (`kontrola/`) | `AccessDenied` |

Nie musiałem pisać żadnej reguły `Deny`. W AWS wszystko jest domyślnie zabronione, więc brak `Allow` wystarczy (implicit deny).

---

## 4. Trudności i co odkryłem

**1. Moje konto nie ma użytkownika root.**
Konto założyłem przez nową rejestrację AWS (logowanie przez GitHub, projekt „Building Things”). W tym modelu nie ma roota — właścicielem konta jest AWS Builder ID. Próba logowania jako root przez e-mail kończy się błędem „An AWS account with that sign-in information does not exist”.

**2. Nie da się ustawić hasła do konsoli dla użytkownika IAM.**
Chciałem utworzyć użytkownika IAM `tadeusz-admin` do pracy w konsoli. W kreatorze nie było w ogóle opcji „Provide user access to the AWS Management Console”. Próba nadania hasła w CloudShell:

```text
$ aws iam create-login-profile --user-name tadeusz-admin --password '***' --no-password-reset-required

An error occurred (AccessDenied) when calling the CreateLoginProfile operation:
User: arn:aws:sts::XXXXXXXXXXXX:assumed-role/AccountFullAccessRole/... is not authorized
to perform: iam:CreateLoginProfile on resource: user tadeusz-admin with an explicit deny
in a service control policy: arn:aws:organizations::...:policy/.../service_control_policy/...
```

Konto jest w organizacji AWS, którą zarządza samo AWS. Polityka SCP (Service Control Policy) blokuje hasła dla użytkowników IAM — działa jak firewall nad całym kontem i wygrywa nawet z pełnymi uprawnieniami mojej roli. Użytkownika usunąłem, bo nie był potrzebny: moja rola `AccountFullAccessRole` może założyć inną rolę, a root by tego nie mógł.

**3. Regionu nie wybieram.**
W nowej rejestracji AWS sam przypisuje region. U mnie to `eu-north-1`, dlatego wszystkie zasoby są tam.

**4. W menu konsoli nie ma przycisku „Switch role”.**
Jest tylko „Switch project” (przełącza konta, a nie role). Formularz zmiany roli da się otworzyć adresem `https://signin.aws.amazon.com/switchrole?roleName=tadeusz-cc-s3-reader&account=<ACCOUNT_ID>`. Za pierwszym razem link otworzył logowanie użytkownika IAM z hasłem, bo w tej karcie nie byłem zalogowany w konsoli. Po zalogowaniu pokazał się prawidłowy formularz Switch Role.

**5. Konsola S3 nie pobierze pliku roli z samym `GetObject`.**
Po przełączeniu na rolę czytelnika strona pliku w konsoli pokazała błąd „You don't have permission to get object details” z brakującym `s3:ListBucket`, a przycisk Download był wyszarzony — nawet dla mojego pliku. Konsola przed pobraniem chce wylistować bucket. W terminalu `get-object` robi tylko jedną operację, dlatego test robiłem w CloudShell. Ten błąd przy okazji potwierdza, że rola ma bardzo wąskie uprawnienia.

![Konsola S3 jako rola czytelnika](img/04-konsola-listbucket.png)

**6. Pułapka w teście odmowy.**
Bez `s3:ListBucket` S3 zwraca `AccessDenied` także dla pliku, który nie istnieje. Literówka w kluczu kontrolnym dałaby więc „udany” test. Dlatego przed testem sprawdziłem `head-object`, że plik kontrolny istnieje (76 B).

**7. Numer konta w commicie.**
W jednym commicie zostawiłem prawdziwy numer konta. Zamieniłem go na `<ACCOUNT_ID>` i nadpisałem commit. Numer konta nie jest hasłem, ale dowody w publicznym repo trzeba anonimizować.

---

## 5. Jaki błąd wykrywa mój test

- **Odczyt pliku kontrolnego** wykrywa za szeroką politykę. Gdyby w `Resource` było `tadeusz-cc-platnosci-7f3a/*` albo w `Action` było `s3:*`, druga próba by się udała.
- **Odczyt własnego pliku** wykrywa za wąską lub błędną politykę — literówkę w nazwie bucketu, brak `/*` albo plik pod złym prefiksem.
- **`head-object` i `get-caller-identity`** wykluczają fałszywy wynik: odmowę na nieistniejącym pliku albo test zrobiony złą tożsamością.
