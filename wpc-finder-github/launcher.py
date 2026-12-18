import threading, webbrowser
import uvicorn
from app import app

if __name__ == "__main__":
    print("WPC 조회 프로그램 실행 중... 이 창을 닫으면 종료됩니다.")
    threading.Timer(2, lambda: webbrowser.open("http://localhost:8000")).start()
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")
