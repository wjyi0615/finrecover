# FinRecover

**Don't just back up. Be ready to recover.**

복구 준비도를 중심에 둔 경량 셀프호스팅 인프라 운영 플랫폼입니다.
애플리케이션 소스 수정 없이 PostgreSQL 도구와 Restic을 연결하고,
백업을 실제로 복구할 수 있는지 확인하는 운영 흐름을 목표로 합니다.

**현재 상태: Experimental / Phase 0.** 구현된 기능은 CLI 도움말과 버전
출력뿐입니다. 백업, 복구, 설정 검증, 작업 이력은 아직 구현하지 않았습니다.
운영 데이터 보호 용도로 사용하지 마세요. PyPI에도 배포하지 않았습니다.

## 개발 환경 실행

Python 3.12+와 [uv](https://docs.astral.sh/uv/getting-started/installation/)가 필요합니다.
현재 브랜치를 받은 디렉터리에서 실행합니다.

```sh
uv sync --locked --group dev
uv run --locked finrecover --help
uv run --locked finrecover --version
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pytest
uv build --no-sources
```

Phase 0에서는 DB, Docker, Restic, 인증 정보가 필요하지 않습니다.
인자 없이 실행하면 도움말을 표시합니다. 도움말·버전은 종료 코드 0,
지원하지 않는 명령·옵션은 2입니다. 운영 명령 및 JSON 출력은 후속 구현입니다.

## v0.1.0 목표 및 한계

YAML 검증, PostgreSQL 논리 백업, Restic 저장·조회, 격리된 빈 DB 복구,
복구 후 검증, SQLite 이력, Docker Compose 통합 테스트를 개발합니다.
Restic 파일 무결성과 데이터베이스 복구 가능 여부는 별개로 확인합니다.
Web UI, 상주 서버, AI, 스케줄러, 범용 플러그인 시스템은 이번 범위가 아닙니다.

대상 플랫폼은 Linux AMD64/ARM64입니다. CI 정의는 두 아키텍처에서 Python
3.12/3.13을 검사하지만, 정의만으로 실제 실행 성공을 주장하지 않습니다.
macOS 로컬 검증과 Linux CI 결과는 구분해 PR에 기록합니다.

[요구사항](docs/requirements-v0.1.md) · [설계](docs/architecture.md) ·
[복구 안전성](docs/recovery.md) · [로드맵](ROADMAP.md) ·
[기여](CONTRIBUTING.md) · [보안](SECURITY.md) · [Apache-2.0](LICENSE)
