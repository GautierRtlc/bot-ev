FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 TZ=Europe/Paris DB_PATH=/data/bets.db
WORKDIR /app
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt   # fige a la construction, plus au demarrage
COPY app/ .
# le moteur ecrit "cycle ok" dans bot.log a chaque cycle : bot.log doit etre recent
HEALTHCHECK --interval=2m --timeout=10s --start-period=3m --retries=3 \
  CMD python -c "import os,time,sys; p='/data/bot.log'; sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<600 else 1)"
CMD ["python", "-u", "bot.py"]
