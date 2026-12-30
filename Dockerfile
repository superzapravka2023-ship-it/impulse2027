FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py bybit.py engine.py strategy.py state.py pnl_chart.py market_ws.py bybit_signal_ws.py fast_ladder.py stall.py ./
COPY fonts ./fonts
CMD ["python","-u","app.py"]
