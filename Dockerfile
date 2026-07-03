FROM python:3.11-slim

WORKDIR /app

# Dependências de sistema mínimas
RUN apt-get update && apt-get install -y --no-install-recommends \
        gcc \
    && rm -rf /var/lib/apt/lists/*

# Instala dependências Python antes de copiar o código (melhor cache de camadas)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Código da aplicação
COPY 07_autorizacoes.py app.py common.py db.py whatsapp_app.py ./

# Banco de dados de pedidos (gerado via seed_db.py, commitado no repo)
COPY pedidos.db ./

# Usuário não-root por segurança
RUN useradd -m -u 1000 carol && chown -R carol:carol /app
USER carol

ENV PORT=8080
EXPOSE 8080

CMD ["gunicorn", "app:app", \
     "--bind", "0.0.0.0:8080", \
     "--workers", "1", \
     "--timeout", "120", \
     "--access-logfile", "-", \
     "--error-logfile", "-"]
