# Imagem de produção da API do Ryzer.
FROM python:3.12-slim

# Sem .pyc no container e logs saindo na hora (sem buffer).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app

# Dependências primeiro: essa camada só é refeita quando o requirements muda.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Não rodar como root dentro do container.
RUN useradd --create-home ryzer && chown -R ryzer /app
USER ryzer

EXPOSE 8000

# As migrações rodam na subida da aplicação (com advisory lock entre os
# workers), então não precisa de passo extra antes do gunicorn.
CMD gunicorn backend.main:app -w ${WEB_CONCURRENCY:-2} -k uvicorn.workers.UvicornWorker -b 0.0.0.0:${PORT}
