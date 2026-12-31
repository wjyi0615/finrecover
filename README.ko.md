# FinRecover

[![PyPI](https://img.shields.io/pypi/v/finrecover)](https://pypi.org/project/finrecover/)
[![CI](https://github.com/wjyi0615/finrecover/actions/workflows/ci.yml/badge.svg)](https://github.com/wjyi0615/finrecover/actions/workflows/ci.yml)
[![License](https://img.shields.io/pypi/l/finrecover)](LICENSE)

**이미 가지고 있는 PostgreSQL 백업을 검사합니다.**

복구가 오류 없이 끝나도 데이터 절반이 사라져 있을 수 있습니다.

FinRecover는 디스크나 restic 저장소에 있는 `pg_dump` 파일을 일회용 컨테이너에 복구하고, 잘린 곳이
없는지 확인한 뒤 컨테이너를 지웁니다. 지금 쓰는 백업 작업은 바꾸지 않아도 됩니다. 띄워 둘 서버 없이 명령
하나로 동작하므로, cron이나 CI에서 백업 작업 바로 옆에 붙일 수 있습니다.

[English](README.md) · [변경 기록](CHANGELOG.md) · [로드맵](ROADMAP.md)

| 망가진 백업 | `psql` / `pg_restore` | FinRecover |
| --- | --- | --- |
| 테이블 중간에서 잘린 SQL | 성공, 20,000행 중 9,999행 | `FAILED` |
| 테이블 사이에서 잘린 SQL | 성공, 테이블 두 개가 비어 있음 | `FAILED` |
| 잘린 tar | 끝나지 않음 | `FAILED` |
| 잘린 custom 아카이브 | 오류 | `FAILED` |
| 파일에서 행 하나가 지워짐 | 성공 | 못 잡음 |

[13가지 전체 결과, 못 잡는 경우, 직접 해 보는 방법](docs/broken-backups.md)

백업을 만들고 예약하는 일까지 맡길 도구를 찾는다면 [Databasus](https://github.com/databasus/databasus)가 있습니다.
FinRecover는 이미 있는 백업을 검사합니다.

## 빠른 시작

```sh
pipx install finrecover        # 또는: uv tool install finrecover

finrecover verify --local ./shop.dump
```

```text
./shop.dump  2026-12-26T19:44:22+09:00

Read local file          PASS   custom dump
Restore in container     PASS   PostgreSQL 16, 0.1s
Compare with dump        PASS   4 tables, 3,717 rows

RESTORABLE
Every table holds as many rows as the dump. FinRecover did not see the source database,
so changes made before the dump cannot be detected.
```

Docker가 필요하고, custom·tar 아카이브에는 `pg_restore`도 필요합니다. 덤프 파일은 읽기만 합니다. 백업이 끝난
뒤에 실행하세요. 읽는 도중 파일이 바뀌면 판정하지 않고 알려 줍니다.

### restic에 있는 덤프

```sh
# restic이 읽는 환경변수 그대로
export RESTIC_REPOSITORY=s3:s3.amazonaws.com/my-backups
export RESTIC_PASSWORD_FILE=~/.restic-password

finrecover verify --file /shop.dump
```

`--file`에는 `restic ls`에 보이는 스냅샷 안의 경로를 씁니다.
`pg_dump -Fc shop | restic backup --stdin --stdin-filename shop.dump`로 만든 백업은 `/shop.dump`에 있고,
디렉터리째 백업한 파일은 `/var/backups/shop.sql.gz`처럼 원래 전체 경로 그대로입니다.

- 그 파일이 들어 있는 가장 최근 스냅샷을 씁니다. `--host`, `--tag`, `--snapshot`으로 좁힐 수 있습니다.
- custom(`-Fc`), tar(`-Ft`) 아카이브와 plain SQL 덤프를 지원하고, gzip으로 압축돼 있어도 됩니다.
  directory 형식 덤프와 `pg_dumpall` 결과는 지원하지 않습니다.
  `--inserts`로 만든 덤프는 `UNSUPPORTED`로 표시합니다. FinRecover는 `COPY` 데이터의 행 수를 세기 때문입니다.
- restic은 `--no-lock`으로 읽기 명령만 실행합니다. 읽기 전용이나 append-only 자격증명으로도 동작하고,
  restic이 지원하는 모든 저장소를 쓸 수 있습니다.
- 설정 파일과 DB 접속 정보가 필요 없습니다. FinRecover는 원본 DB에 접속하지 않습니다.

DB가 없어도 됩니다. 저장소를 받아 `./demo/run-recovery-drill.sh`를 실행하면 Docker만으로 백업, 이후 변경,
새 DB로 복구까지 돌려볼 수 있습니다. [데모 설명](demo/README.md)을 참고하세요.

## 매일 자동으로 돌리기

종료 코드는 0이면 복구됨, 1이면 백업이 깨졌거나 검사를 못 함(예: 파일이 없거나 Docker가 꺼져 있음),
2면 잘못된 입력, 3이면 판단할 수 없음입니다(예: 공식 이미지에 없는 확장 기능). `--track`을 쓰면
복구는 되지만 지난번보다 데이터가 줄었을 때 4입니다. 0이 아니면 알림을 보내면 됩니다.

**cron**, 밤 백업이 끝난 뒤:

```cron
30 4 * * *  . /etc/finrecover.env && finrecover verify --file /shop.dump --json >> /var/log/finrecover.log 2>&1 || /usr/local/bin/alert "shop backup failed its restore check"
```

디스크에 있는 덤프 파일이면 `--file` 대신 `--local /var/backups/shop.dump`를 쓰세요. restic 환경변수는 필요 없습니다.

**GitHub Actions**, 정해진 시간에. 러너에는 Docker가 이미 있습니다. 직접 맞춰 쓰는 예시이며,
이 워크플로 자체를 테스트한 것은 아닙니다.

```yaml
name: Restore check
on:
  schedule:
    - cron: '30 19 * * *'   # 한국 시간 04:30
jobs:
  verify:
    runs-on: ubuntu-24.04
    steps:
      - run: sudo apt-get update && sudo apt-get install -y restic postgresql-client
      - run: pipx install finrecover
      - run: finrecover verify --file /shop.dump
        env:
          RESTIC_REPOSITORY: ${{ secrets.RESTIC_REPOSITORY }}
          RESTIC_PASSWORD: ${{ secrets.RESTIC_PASSWORD }}
          AWS_ACCESS_KEY_ID: ${{ secrets.AWS_ACCESS_KEY_ID }}
          AWS_SECRET_ACCESS_KEY: ${{ secrets.AWS_SECRET_ACCESS_KEY }}
```

`pg_restore`는 아카이브를 만든 `pg_dump`와 같거나 더 새 버전이어야 합니다. Ubuntu 24.04의
`postgresql-client`는 16이므로, PostgreSQL 17 이상에서 만든 덤프라면
[PostgreSQL apt 저장소](https://www.postgresql.org/download/linux/ubuntu/)에서 새 클라이언트를 설치하세요.

## 백업에서 데이터가 사라지면 알아채기

테이블 하나를 빠뜨린 덤프나, 누군가 테이블을 비운 뒤에 받은 덤프도 복구는 됩니다. `--track`에 원하는
이름을 주면, 그 이름으로 마지막에 통과한 덤프와 이번 덤프를 비교합니다.

```sh
finrecover verify --local ./shop-2026-12-31.dump --track shop
```

```text
./shop-2026-12-31.dump  2026-12-31T04:30:02+09:00

Read local file          PASS   custom dump
Restore in container     PASS   PostgreSQL 16, 0.4s
Compare with dump        PASS   2 tables, 2,300 rows
Compare with last dump   FAIL   2026-12-30T04:30:02+09:00
  - table public.orders: 20,000 -> 300 rows (-98.5%)
  - table public.payments: no data in the dump, had 15,000 rows

SHRUNK
The dump restores completely, but holds less data than the last accepted one. If that is intended, run once with --accept.
```

- 첫 실행에는 비교할 대상이 없습니다. 그렇다고 알려 주고 행 수를 저장합니다.
- 테이블마다 행이 20%까지 줄어드는 것은 허용합니다. `--max-drop PERCENT`로 바꿀 수 있습니다.
- 원래 자주 줄어드는 테이블은 `--ignore-table 'public.sessions'`로 뺍니다. `'public.events_*'` 같은
  패턴도 되고, 여러 번 쓸 수 있습니다.
- 데이터가 돌아오거나 `--accept`로 한 번 실행할 때까지 매번 알립니다.
- 테이블 이름과 행 수를 `~/.local/state/finrecover`나 `--state-dir`에 저장합니다. 매번 빈 상태로 시작하는
  CI 러너에서는 이 디렉터리를 저장했다가 되살려야 합니다. 그러지 않으면 매번 첫 실행이 됩니다.

첫 실행 때 이미 없던 데이터, 바뀐 값, 매번 허용치 안에서 조금씩 줄어드는 손실은 못 잡습니다.

## `RESTORABLE`이 증명하는 것과 못 하는 것

`RESTORABLE`은 PostgreSQL이 덤프 전체를 오류 없이 복구했고, 각 테이블의 행 수가 덤프의 `COPY` 데이터와
같다는 뜻입니다. 잘린 덤프는 실패합니다. 행의 내용을 하나씩 비교하지는 않습니다.
테이블 데이터가 없는 덤프는 `UNSUPPORTED`입니다.

덤프를 받을 때 원본 DB와 같았는지는 알 수 없습니다. 엉뚱한 DB에서 받았거나 스키마 하나를 조용히
빠뜨린 덤프도 복구는 됩니다. `--track`은 나중 덤프가 이전 덤프보다 줄어들면 알아챕니다. 더 엄격하게 확인하려면 FinRecover로 백업하세요. 덤프와 같은 DB 스냅샷에서
테이블별 행 수와 내용을 기록하고, `verify`가 복구된 데이터를 그 기록과 비교합니다.

```sh
finrecover init                          # finrecover.yaml 생성, 서비스 이름을 shop으로
export DATABASE_URL='postgresql://USER:PASSWORD@HOST:5432/shop?sslmode=require'
finrecover backup shop
finrecover verify shop
```

```text
shop  d9c5feb990d7  2026-12-23T12:46:11+00:00

Backup integrity         PASS
Restore in container     PASS   PostgreSQL 16, 4.0s
Compare with backup      PASS   4 tables, 1,020,105 rows

VERIFIED
```

두 검사 모두 공식 `postgres` 이미지에 없는 확장 기능, 역할과 권한, 대형 객체 내용은 확인하지 않습니다.
[자세한 한계](docs/backup.md#verify-a-backup)를 참고하세요.

## 되살리기

```sh
finrecover restore shop --into shop_restored
```

원본 서버나 `--server ENV_NAME`으로 지정한 다른 서버에 **새** DB를 만들고 백업과 비교합니다. 같은 이름이
있으면 멈추고, 덮어쓰기 옵션은 없습니다. 데이터가 완전하고 일치할 때만 새 이름이 생깁니다. 소유자와
권한을 정리한 뒤 애플리케이션 연결은 직접 바꾸세요. 백업의 SQL이 그 서버에서 실행되므로 믿을 수 있는
저장소만 쓰고, 슈퍼유저가 아니라 `CREATEDB` 권한이 있는 계정을 쓰세요.

## 다른 도구와의 차이

[Databasus](https://github.com/databasus/databasus), [BackupDrill](https://github.com/backupdrill/cli)처럼
백업을 실제로 복구해 보는 도구가 여럿 있습니다. 이 도구들은 자기가 만든 백업을 검증합니다.
FinRecover는 다른 도구나 단순한 스크립트로 만든 덤프를 디스크에 있든 restic에 있든 검증하므로, 백업 방식을 바꾸지 않고
복구 확인만 추가할 수 있습니다. 따로 띄울 서비스, 웹 UI, 에이전트가 없는 CLI 하나입니다.

[restore-drill](https://hub.docker.com/r/mrvi0/restore-drill)과
[restoredrill](https://github.com/ahmadpiran/restoredrill)도 디스크나 S3에 이미 있는 덤프를 복구해 봅니다. 데이터가
얼마나 최신인지 확인하거나 직접 쓴 SQL을 돌릴 수도 있는데, FinRecover에는 없는 기능입니다. FinRecover는 restic
저장소를 읽고, 테이블별 행 수를 덤프 자체와 비교하며, `--track`을 쓰면 마지막으로 통과한 덤프와도 비교합니다.

## 필요한 것

| 명령 | 필요한 것 |
| --- | --- |
| `verify --local` | Docker, `pg_restore`(custom·tar 아카이브일 때) |
| `verify --file` | Docker, Restic, `pg_restore`(custom·tar 아카이브일 때) |
| `backup`, `verify`, `restore` | Docker(`verify`만), Restic, PostgreSQL 클라이언트 도구 |
| `compare` | PostgreSQL 쪽에 `psql` |

Linux나 macOS에서 Python 3.12 이상. `verify`는 덤프의 메이저 버전에 맞는 공식 `postgres` 이미지를 쓰고,
없으면 내려받습니다. `finrecover doctor`로 설치 상태와 Docker 엔진이 응답하는지 확인할 수 있습니다.

macOS에서 Homebrew를 쓴다면 `pg_restore`는 `libpq`에 들어 있고, Homebrew가 PATH에 넣지 않습니다.

```sh
brew install restic libpq
export PATH="$(brew --prefix libpq)/bin:$PATH"   # 이 줄을 ~/.zshrc에 추가하세요
```

Docker Desktop이나 OrbStack처럼 로컬 소켓을 쓰는 Docker 엔진이면 됩니다. `verify --local`과 `verify --file`은 Mac의
OrbStack에서 실행해 봤고, CI는 Linux를 다룹니다.

## 덤으로: 두 데이터베이스 비교

업그레이드나 이전 후 새 DB에 같은 행이 있는지 확인합니다. PostgreSQL, MySQL, MariaDB를 어떤 조합으로든
비교할 수 있고, 읽기만 합니다.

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

여기서는 행 수가 같아서, 개수만 셌다면 세 가지 차이를 모두 놓쳤을 겁니다.

- 비교 전에 쓰기를 멈추거나 복제가 따라잡게 하세요. 모든 테이블을 끝까지 읽습니다.
- 서로 다른 엔진 사이에서 float, JSON, 배열은 정확히 같은 형태가 없어 `not compared`로 표시하고,
  결과는 `SAME`이 아니라 `INCOMPLETE`입니다.
- 시간대 없는 날짜·시간이 `timestamptz`로 바뀌었다면 `--timezone`에 이전 도구가 쓴 시간대를 주세요.
- 행은 기본 키로 표시하므로 출력에 키 값이 나옵니다.
- MySQL 테이블은 일관된 읽기를 위해 InnoDB여야 합니다. 시퀀스, auto-increment 값, 대형 객체는 비교하지 않습니다.

## 설계 결정

- [일회용 컨테이너에서 검증](docs/decisions/0010-disposable-verify.md): 도구가 대상을 직접 만들기 때문에 사용자의 DB에 쓸 수 없습니다.
- [다른 도구가 만든 백업 검증](docs/decisions/0012-verify-existing-backups.md): restic은 읽기 전용으로 쓰고, 원본을 보지 못했으므로 결과를 `RESTORABLE`로 따로 둡니다.
- [마지막으로 통과한 덤프와 비교](docs/decisions/0014-track-row-counts.md): 누군가 받아들일 때까지 손실을 계속 알립니다.
- [새 DB로만 복구](docs/decisions/0011-restore-into-new-database.md): 이미 있는 이름은 서버가 거부합니다.
- [업로드 전에 덤프를 저장](docs/decisions/0003-backup-boundary.md): 디스크와 해시 계산이 더 들지만, `pg_dump`가 성공했는지 먼저 확인합니다.
- [작업 기록마다 조건부 업데이트 하나](docs/decisions/0005-local-job-history.md): 두 작업이 같은 기록을 동시에 끝낼 수 없습니다.

전체 결정은 [docs/decisions](docs/decisions/)에 있습니다.

## 기여와 보안

FinRecover는 실험 단계입니다. 운영 데이터를 이 도구 하나로만 보호하지 마세요.

[CONTRIBUTING.md](CONTRIBUTING.md)와 [SECURITY.md](SECURITY.md)를 읽어 주세요. 보안 경계와 알려진 위험은
[docs/security.md](docs/security.md)에 있습니다. 라이선스는 [Apache-2.0](LICENSE)입니다.
