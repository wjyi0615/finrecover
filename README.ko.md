# FinRecover

**restic에 쌓아 둔 PostgreSQL 백업, 정말 복구될까?**

FinRecover는 restic 저장소의 PostgreSQL 백업을 일회용 컨테이너에 복구하고, 모든 테이블을 확인한 뒤
컨테이너를 지웁니다. 이미 만들고 있는 백업을 그대로 검증하고, 서버 없이 명령 하나로 동작해서
기존 백업 작업 옆에 cron이나 CI로 붙일 수 있습니다.

| 질문 | 명령 |
| --- | --- |
| cron이 저장한 덤프, 복구될까? | `finrecover verify --file /shop.dump` |
| 원래 DB 내용이 다 들어 있을까? | `finrecover backup shop` 후 `finrecover verify shop` |
| 사고 후 되살리기 | `finrecover restore shop --into shop_restored` |

[English](README.md) · [로드맵](ROADMAP.md) · [설계](docs/architecture.md)

## 이미 있는 백업 검증하기

스크립트가 이미 `pg_dump -Fc shop | restic backup --stdin --stdin-filename shop.dump`를 실행하거나
`shop.sql.gz` 파일을 백업하고 있다면, 그 파일을 지정하면 됩니다. `restic`과 같은
`RESTIC_REPOSITORY`, `RESTIC_PASSWORD_FILE` 환경변수를 쓰고, 설정 파일이나 DB 접속 정보는 필요 없습니다.

```sh
export RESTIC_REPOSITORY=s3:s3.amazonaws.com/my-backups RESTIC_PASSWORD_FILE=~/.restic-pw
finrecover verify --file /shop.dump
```

```text
/shop.dump  74acbed7570a  2026-12-26T19:44:22+09:00

Read from Restic         PASS   custom dump
Restore in container     PASS   PostgreSQL 16, 0.1s
Compare with dump        PASS   4 tables, 3,717 rows

RESTORABLE
Every table holds the rows in the dump. FinRecover did not see the source database,
so changes made before the dump cannot be detected.
```

- 그 파일이 들어 있는 가장 최근 스냅샷을 고릅니다. `--host`, `--tag`, `--snapshot`으로 좁힐 수 있습니다.
- custom(`-Fc`), tar(`-Ft`) 아카이브와 plain SQL 덤프를 지원하고, gzip으로 압축돼 있어도 됩니다.
  directory 형식 덤프와 `pg_dumpall` 결과는 지원하지 않습니다.
- restic은 `--no-lock`으로 읽기 명령만 실행하므로 읽기 전용이나 append-only 자격증명으로도 동작합니다.
  restic이 지원하는 모든 저장소를 쓸 수 있습니다.
- 잘리거나 깨진 덤프는 종료 코드 1로 실패합니다. 3은 판단할 수 없었다는 뜻입니다
  (예: 공식 이미지에 없는 확장 기능).

## 원래 DB 내용이 다 들어 있는지 증명하기

덤프가 문제없이 복구돼도, 잘못된 DB에서 받았거나 형식은 멀쩡하게 잘렸다면 행이 빠져 있을 수 있습니다.
FinRecover로 백업하면 같은 DB 스냅샷에서 테이블별 행 수와 내용도 기록하고, `verify`가 복구된
데이터를 그 기록과 비교합니다.

```sh
finrecover backup shop
finrecover verify shop
```

```text
shop  d9c5feb990d7  2026-12-23T12:46:11.011169+00:00

Backup integrity         PASS
Restore in container     PASS   PostgreSQL 16, 4.0s
Compare with backup      PASS   4 tables, 1,020,105 rows

VERIFIED
```

`verify`는 원본 DB에 접속하지 않으며, 복구 대상을 지정하는 옵션도 없습니다.

## 다른 도구와의 차이

[Databasus](https://github.com/databasus/databasus), [BackupDrill](https://github.com/backupdrill/cli)처럼
백업을 실제로 복구해 보는 도구가 여럿 있습니다. 이 도구들은 자기가 만든 백업을 검증합니다.
FinRecover는 다른 도구나 단순한 스크립트가 restic에 저장한 덤프도 검증하므로, 백업 방식을 바꾸지 않고
복구 확인만 추가할 수 있습니다. 따로 띄울 서버, 웹 UI, 에이전트가 없는 CLI 하나입니다.

## 되살리기

```sh
finrecover restore shop --into shop_restored
```

원본 서버나 `--server 환경변수이름`으로 고른 서버에 **새** 데이터베이스를 만들고 백업과 비교합니다.
같은 이름이 이미 있으면 멈추며, 덮어쓰기 옵션은 없습니다. 데이터가 완전하고 백업과 일치할 때만 그
이름이 생깁니다. 소유자와 권한을 설정하고 앱을 전환하는 일은 직접 하세요. 백업 안의 SQL이 그 서버에서
실행되므로 믿을 수 있는 저장소만 쓰고, 슈퍼유저 대신 `CREATEDB` 권한만 있는 계정을 쓰세요.

## 덤으로: 두 데이터베이스 비교

업그레이드나 이전 후 새 DB에 같은 데이터가 있는지 확인합니다. PostgreSQL, MySQL, MariaDB를
어떤 조합으로든 비교할 수 있습니다.

```sh
export OLD_DB='mysql://USER:PASSWORD@HOST:3306/shop'
export NEW_DB='postgresql://USER:PASSWORD@HOST:5432/shop'
finrecover compare OLD_DB NEW_DB --timezone Asia/Seoul
```

```text
DIFFERENT  customers  20,000 rows
           only in OLD_DB: id=500
           only in NEW_DB: id=99999
DIFFERENT  orders  500,000 rows
           contents differ: id=77777 (amount)

DIFFERENT (2 of 2 tables)
```

행 수는 같아서 개수만 세면 세 가지 모두 놓칩니다. 읽기 전용이며, PostgreSQL을 비교할 때만
`psql`이 필요합니다.

- 먼저 쓰기를 멈추거나 복제가 따라잡게 하세요. 모든 테이블을 끝까지 읽습니다.
- 엔진이 다르면 실수, JSON, 배열은 정확히 같은 형태로 맞출 수 없습니다. `not compared`로 표시하고
  결과도 `SAME`이 아니라 `INCOMPLETE`로 끝냅니다.
- 시간대 없는 날짜·시각이 `timestamptz`로 바뀌었다면 이전 도구를 실행한 시간대를
  `--timezone`으로 알려 주세요.
- 다른 행은 기본 키로 표시하므로 출력에 키 값이 나옵니다. 기본 키가 없는 테이블은 비교는 하지만
  어느 행인지 짚지 못합니다.
- MySQL 테이블은 InnoDB여야 일관되게 읽습니다. 시퀀스, 자동 증가 값, 대형 객체는 비교하지 않습니다.

종료 코드: 같음 0, 다름 1, 입력 오류 2, 일부 비교 못 함 또는 비교 불가 3.

## 준비

Python 3.12+, [uv](https://docs.astral.sh/uv/getting-started/installation/), Docker,
[Restic](https://restic.net), PostgreSQL 클라이언트 도구가 필요합니다.
`compare`는 PostgreSQL을 비교할 때만 `psql`이 필요합니다.

```sh
uv tool install finrecover  # 또는: pip install finrecover
finrecover init             # finrecover.yaml 생성. 서비스 이름을 shop으로 바꾸세요
export DATABASE_URL='postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require'
export RESTIC_REPOSITORY=/path/to/repository RESTIC_PASSWORD=...
restic init                 # 새 저장소라면 한 번만
finrecover doctor
```

DB가 없다면 저장소를 받은 뒤 Docker만으로 `./demo/run-recovery-drill.sh`를 실행해 볼 수 있습니다.
[합성 데이터 데모](demo/README.md)를 참고하세요.

## 현재 지원 범위

| 기능 | 상태 |
| --- | --- |
| `backup`, `snapshots`: PostgreSQL 덤프를 암호화된 Restic 스냅샷으로 저장 | 지원 |
| `compare`: PostgreSQL, MySQL, MariaDB를 어떤 조합으로든 비교 | 지원 |
| `verify --file`: 다른 도구로 만든 덤프, 모든 restic 저장소 | 지원 |
| `verify`: 일회용 컨테이너에 복구해 백업 시점 기록과 비교 | 지원 |
| `restore`: 서버의 새 DB로 복구, 기존 DB는 덮어쓰지 않음 | 지원 |
| `status`, `history`: 작업 이력을 로컬 SQLite에 기록 | 지원 |

실험 단계입니다. 운영 데이터의 유일한 백업으로 쓰지 마세요. 공식 이미지에 없는 확장,
역할과 권한, 대형 객체의 내용은 `verify`가 확인하지 못합니다.
[전체 제한사항](docs/backup.md#verify-a-backup)을 확인하세요.

## 설계 결정

- [작고 동기적인 CLI부터](docs/decisions/0001-minimal-cli.md): 정확성을 확인하는 데 서버나 큐는 필요 없습니다.
- [업로드 전에 덤프를 먼저 저장](docs/decisions/0003-backup-boundary.md): 디스크와 해시 계산 비용이 들지만, `pg_dump` 성공을 확인한 뒤에 업로드합니다.
- [새 DB로만 복구](docs/decisions/0011-restore-into-new-database.md): 이미 있는 이름은 서버가 직접 거부합니다.
- [작업 기록은 조건부 UPDATE 한 번으로 종료](docs/decisions/0005-local-job-history.md): 두 프로세스가 같은 작업을 동시에 완료 처리할 수 없습니다.
- [시험마다 새 클러스터](docs/decisions/0007-closed-allocation.md): 기존 서버나 출처가 불분명한 서버를 복구 대상으로 쓰지 않습니다.
- [일회용 컨테이너에서 검증](docs/decisions/0010-disposable-verify.md): 복구 대상을 도구가 직접 만들기 때문에 사용자의 DB에 쓸 수 없습니다.

전체 결정은 [docs/decisions](docs/decisions/)에 있습니다.

## 개발 환경 실행

Python 3.12+와 [uv](https://docs.astral.sh/uv/getting-started/installation/)가 필요합니다.
현재 브랜치를 받은 디렉터리에서 실행합니다.

```sh
uv sync --locked --group dev
uv run --locked finrecover --help
uv run --locked finrecover --version
uv run --locked finrecover init
# finrecover.yaml이 참조하는 환경변수를 설정한 후 실행
uv run --locked finrecover validate --json
uv run --locked finrecover doctor --json
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
uv build --no-sources
```

`init`은 기본 `finrecover.yaml`을 권한 0600으로 생성하며 기존 파일·디렉터리·
심볼릭 링크를 덮어쓰지 않습니다. 다른 경로는 `init --config PATH`로 지정합니다.
`validate` 실행 전 `DATABASE_URL`, `RESTIC_REPOSITORY`,
`RESTIC_PASSWORD`를 안전한 방식으로 환경변수에 설정하세요. YAML에는 값이 아닌
변수 이름만 저장합니다. `.env` 자동 로딩과 `${...}` 치환은 제공하지 않습니다.

검증은 오프라인으로 스키마와 환경변수의 존재·빈 값만 확인합니다. DB 접속,
인증 성공, 복구 대상의 안전성을 증명하지 않습니다. `doctor`는 PostgreSQL 도구와
Restic의 버전 명령만 실행합니다. 필수 도구가 없으면 종료 코드 1이며,
Docker는 선택 항목으로 표시되지만 `verify`에는 필요합니다. 단위 테스트는 해당 도구 설치가 필요 없습니다.

종료 코드: 성공 0, 실행·필수 도구 실패 1, 설정·사용법 오류 또는 기존 파일 충돌 2,
`verify`가 백업을 판단할 수 없으면 3.
구현된 명령은 `--json` 출력을 지원합니다. 입력값·환경변수 값·
원시 외부 도구 오류·로컬 절대 경로를 출력하지 않습니다.
서비스 이름은 영문 소문자로 시작하고 소문자·숫자·`_`·`-`로 된 1–63자이며 중복을
허용하지 않습니다. 설정 버전은 정수 1이고 모든 필수 필드가 있어야 합니다.
알 수 없는 필드, 중복 YAML 키, alias/merge key, 64 KiB 초과 및 과도한 중첩은 거부합니다.
[전체 설정 규칙과 제한사항](docs/configuration.md)을 확인하세요.

[요구사항](docs/requirements-v0.1.md) · [설계](docs/architecture.md) ·
[복구 안전성](docs/recovery.md) · [로드맵](ROADMAP.md) ·
[기여](CONTRIBUTING.md) · [보안](SECURITY.md) · [Apache-2.0](LICENSE)
