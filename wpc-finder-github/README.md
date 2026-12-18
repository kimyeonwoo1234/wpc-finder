# WPC 헤드램프 품번 조회

## 로컬 실행
pip install -r requirements.txt && playwright install chromium
uvicorn app:app --port 8000   → http://localhost:8000

## 링크 공유 (배포)
Dockerfile 포함. Render / Railway / Fly.io 등에 GitHub 저장소 연결 후 배포하면
발급된 URL을 공유하면 됩니다. (Playwright가 필요하므로 Docker 배포 권장, 메모리 1GB 이상)

## 문제 해결
화면의 "디버그 스크린샷"을 켜고 조회하면 단계별 화면이 나옵니다.
사이트 구조에 따라 app.py의 선택자(개인정보 수정 / 차대번호 / WPC 접속하기)를 조정하세요.
