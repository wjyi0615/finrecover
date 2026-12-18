# FinRecover

**Don't just back up. Be ready to recover.**

FinRecover는 실험 단계의 Python CLI입니다. PostgreSQL을 암호화된 Restic 스냅샷으로
백업하고, 백업을 격리된 새 데이터베이스에 복구해 백업한 데이터가 그대로 돌아오는지
확인합니다.

Restic은 스냅샷 파일이 손상되지 않았음을 확인할 수 있지만, 데이터베이스가 실제로
복구되는지, 올바른 시점으로 복구되는지는 알려 주지 않습니다. FinRecover는 복구된
스키마와 행 해시를 백업 시점에 기록한 기대값과 비교합니다.

[English](README.md) · [로드맵](ROADMAP.md) · [설계](docs/architecture.md)

## 한 대에서 복구 훈련 실행하기

Docker를 시작한 뒤 저장소 루트에서 실행하세요. 별도 DB나 인증 정보는 필요 없습니다.

```sh
./demo/run-recovery-drill.sh
cat recovery-report.json
```

```text
PostgreSQL backup         PASS
Encrypted snapshot        PASS
Isolated restore          PASS
Schema verification       PASS
Data hash verification    PASS
Source preservation       PASS
Restored stock: 13 units   |   Source after later receipt: 20 units
```

[합성 데이터 전용 데모](demo/README.md)는 재고 **13개**인 장부를 백업한 뒤 원본에만
7개를 더 입고하고 스냅샷을 복구합니다. 복구 결과는 원본의 현재값 20개가 아니라 13개여야
하므로, 실수로 운영 DB를 복사하면 검증에 실패합니다. 잔액이 같아도 행이 바뀌면 실패합니다.
외부 백업이나 복구 대상은 지정할 수 없습니다. CI가 모든 PR과 main 푸시마다 Linux
x86-64와 ARM64에서 이 명령을 실행합니다([실행 예시](https://github.com/wjyi0615/finrecover/actions/runs/48065410094)).
Docker 없이 Mac에서 실행하는 방법도 안내 문서에 있습니다.

## 현재 지원 범위

| 기능 | 상태 |
| --- | --- |
| `init`, `validate`, `doctor`: 엄격한 YAML, 인증 정보는 환경변수 이름으로만 참조 | 지원 |
| `backup`, `snapshots`: PostgreSQL Custom Format 덤프를 암호화된 Restic 스냅샷으로 저장 | 지원 |
| `status`, `history`: 서비스별 작업 이력을 로컬 SQLite에 기록 | 지원 |
| 중단된 백업 처리: 다음 실행이 잠금을 잡고 미완료 작업을 확인 | 지원 |
| `verify`: 내 스냅샷을 일회용 Docker 컨테이너에 복구해 스키마·행 수를 확인한 뒤 삭제 | 지원 (Docker 필요) |
| `restore`: `verify`와 같지만 확인용으로 컨테이너를 남김 | 지원 (Docker 필요) |
| `recover`: 내 서버에 **새 DB**를 만들어 복구하고 검증, 기존 DB는 덮어쓰지 않음 | 지원 (`psql`, `pg_restore`, `CREATEDB` 권한 필요) |
| 백업 시점 해시와 데이터 비교 | `--capture-evidence`로 만든 백업만 (PostgreSQL 15 정수 프로필) |

운영 데이터를 이 도구 하나로만 보호하지 마세요. PyPI에도 배포하지 않았습니다.

## 내 백업 검증하기

`backup`으로 스냅샷을 하나 이상 저장한 뒤 Docker를 켜고 실행하세요.

```sh
finrecover verify SERVICE --report recovery-report.json
```

복구 대상은 항상 이번 실행을 위해 새로 만든, 네트워크가 없는 컨테이너이고 끝나면
삭제됩니다. 원본 DB에는 접속하지 않습니다.
`--snapshot ID`로 이전 스냅샷을, `--image`로 아카이브에서 읽은 `postgres:<major>` 대신
다른 이미지를 고를 수 있습니다. `finrecover restore SERVICE`는 같은 일을 하되
컨테이너를 남기고 접속 방법을 알려 줍니다.
[ADR 0010](docs/decisions/0010-docker-recovery-target.md)을 참고하세요.

## 사고 후 복구하기

`recover`는 실제 서버에 데이터를 되살립니다. 항상 새 DB로만 복구합니다.

```sh
export RECOVERY_DATABASE_URL='postgresql://restorer:...@db2.internal:5432/postgres'
finrecover recover SERVICE --before 2026-12-18T09:00   # 사고 직전 마지막 스냅샷
```

같은 이름의 DB가 있으면 시작하지 않고, `pg_restore`가 실패하면 이번에 만든 빈 DB만
삭제합니다. 복구 계정에는 `CREATEDB` 권한이 필요합니다. `--keep-owners`를 주지 않으면
객체 소유자는 복구 계정이 됩니다. 확인이 끝나면 애플리케이션 연결을 새 DB로 바꾸세요.
[ADR 0011](docs/decisions/0011-recover-into-new-database.md)을 참고하세요.

백업이 살아남아야 복구할 수 있습니다. 랜섬웨어에 대비하려면 DB 서버가 지울 수 없는 곳
(append-only REST 서버, Object Lock을 켠 S3 등)에 Restic 저장소를 두고, 저장소 비밀번호는
서버 밖에 보관하세요.

## 복구 훈련 흐름

```mermaid
flowchart LR
  S[(원본 PostgreSQL)] -->|pg_dump custom| A[비공개 아카이브 + 서명된 영수증]
  A -->|restic backup| R[(암호화된 Restic 저장소)]
  R -->|가져와 서명 확인| L[제한된 로더<br/>단일 트랜잭션]
  L --> T[(새 클러스터<br/>비공개 소켓, TCP 없음)]
  T --> V[별도 읽기 전용 검증기<br/>카탈로그 + 행 SHA-256]
  V --> J[recovery-report.json<br/>+ 연결된 SQLite 작업 기록]
  S -.->|복구 후에도 그대로인가| V
```

## 설계 결정

- [작고 동기적인 CLI부터](docs/decisions/0001-minimal-cli.md): 정확성을 확인하는 데 서버나 큐는 필요 없습니다.
- [업로드 전에 덤프를 먼저 저장](docs/decisions/0003-backup-boundary.md): 디스크와 해시 계산 비용이 들지만, `pg_dump` 성공을 확인한 뒤에 업로드합니다.
- [독립적인 승인 없이는 DB 쓰기 금지](docs/decisions/0004-restore-authorization.md): 스냅샷은 바이트를 식별할 뿐 누가 만들었는지는 증명하지 않습니다.
- [작업 기록은 조건부 UPDATE 한 번으로 종료](docs/decisions/0005-local-job-history.md): 두 프로세스가 같은 작업을 동시에 완료 처리할 수 없습니다.
- [시험마다 새 클러스터](docs/decisions/0007-closed-allocation.md): 기존 서버나 출처가 불분명한 서버를 복구 대상으로 쓰지 않습니다.

전체 결정은 [docs/decisions](docs/decisions/)에 있습니다.

## 제품 현황 상세

복구 준비도를 중심에 둔 경량 셀프호스팅 인프라 운영 플랫폼입니다.
애플리케이션 소스 수정 없이 PostgreSQL 도구와 Restic을 연결하고,
백업을 실제로 복구할 수 있는지 확인하는 운영 흐름을 목표로 합니다.

**현재는 실험 단계입니다.** 설정 검증과 PostgreSQL Custom Format 백업,
Restic 암호화 저장·서비스별 스냅샷 조회를 제공합니다. 백업 작업 이력은 로컬 SQLite에
기록합니다. 복구·검증은 일회용 Docker 컨테이너에서만 실행합니다.

[Phase 5.2–5.4 실험](https://github.com/wjyi0615/finrecover/pull/62)에서는
일회용 Linux 환경과 합성 데이터로 복구, 독립 검증, 작업 이력 연결을 확인했습니다.
이 실험은 설계 검증용으로 남아 있으며, 일회용 컨테이너 대신 별도 복구 호스트로 복구하는 기능은 지원하지 않습니다.

- `finrecover status`로 서비스별 마지막 작업을 조회합니다.
- `finrecover history SERVICE --limit 10 --json`으로 최근 작업을 조회합니다.
- 백업에 별도 `--state-dir`을 사용했다면 조회에도 같은 경로를 지정하세요.
- 조회 기본값은 20건이며 최대 100건입니다. `running`은 마지막으로 기록된 상태이며
  실제 프로세스가 실행 중인지는 확인하지 않습니다.

비정상 종료 후에는 다음 백업 요청이 서비스 잠금을 확보한 뒤 이전 작업을 확인합니다.
업로드 여부가 불확실하면 새 백업을 시작하지 않고 종료합니다. 표시된 작업 ID로
이력과 Restic 스냅샷을 확인한 뒤 재실행 여부를 결정하세요.

[백업 설정과 제한사항](docs/backup.md)을 먼저 확인하세요.
`finrecover backup SERVICE --json`, `finrecover snapshots SERVICE --json`으로 실행합니다.
Restic 저장소는 운영자가 명시적으로 초기화해야 하며 자동 초기화·삭제는 하지 않습니다.
시작 시각은 정확한 데이터 복구 시점이 아닙니다.
운영 데이터 보호 용도로 사용하지 마세요. PyPI에도 배포하지 않았습니다.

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
`validate` 실행 전 `DATABASE_URL`, `RECOVERY_DATABASE_URL`, `RESTIC_REPOSITORY`,
`RESTIC_PASSWORD`를 안전한 방식으로 환경변수에 설정하세요. YAML에는 값이 아닌
변수 이름만 저장합니다. `.env` 자동 로딩과 `${...}` 치환은 제공하지 않습니다.

검증은 오프라인으로 스키마와 환경변수의 존재·빈 값만 확인합니다. DB 접속,
인증 성공, 복구 대상의 안전성을 증명하지 않습니다. `doctor`는 PostgreSQL 도구와
Restic의 버전 명령만 실행합니다. 필수 도구가 없으면 종료 코드 1이며,
Docker/Compose는 선택 항목입니다. 단위 테스트는 해당 도구 설치가 필요 없습니다.

종료 코드: 성공 0, 실행·필수 도구 실패 1, 설정·사용법 오류 또는 기존 파일 충돌 2.
구현된 명령은 `--json` 출력을 지원합니다. 입력값·환경변수 값·
원시 외부 도구 오류·로컬 절대 경로를 출력하지 않습니다.
서비스 이름은 영문 소문자로 시작하고 소문자·숫자·`_`·`-`로 된 1–63자이며 중복을
허용하지 않습니다. 설정 버전은 정수 1이고 모든 필수 필드가 있어야 합니다.
알 수 없는 필드, 중복 YAML 키, alias/merge key, 64 KiB 초과 및 과도한 중첩은 거부합니다.
[전체 설정 규칙과 제한사항](docs/configuration.md)을 확인하세요.

## v0.1.0 목표 및 한계

YAML 검증, PostgreSQL 논리 백업, Restic 저장·조회, 격리된 빈 DB 복구,
복구 후 검증, SQLite 이력, Docker Compose 통합 테스트가 목표입니다.
운영용 복구·검증 명령은 [Issue #7](https://github.com/wjyi0615/finrecover/issues/7)의
신뢰 및 격리 조건을 충족할 때까지 비활성 상태입니다.
Restic 파일 무결성과 데이터베이스 복구 가능 여부는 별개로 확인합니다.
Web UI, 상주 서버, AI, 스케줄러, 범용 플러그인 시스템은 이번 범위가 아닙니다.

대상 플랫폼은 Linux AMD64/ARM64입니다. CI 정의는 두 아키텍처에서 Python
3.12/3.13을 검사하지만, 정의만으로 실제 실행 성공을 주장하지 않습니다.
macOS 로컬 검증과 Linux CI 결과는 구분해 PR에 기록합니다.

[요구사항](docs/requirements-v0.1.md) · [설계](docs/architecture.md) ·
[복구 안전성](docs/recovery.md) · [로드맵](ROADMAP.md) ·
[기여](CONTRIBUTING.md) · [보안](SECURITY.md) · [Apache-2.0](LICENSE)
