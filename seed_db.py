"""
Popula o banco SQLite local (pedidos.db) a partir de base-autorizacoes.xlsx.
Execute uma única vez:  python seed_db.py
"""
import os
import re
import sqlite3
import pandas as pd

BASE      = os.path.dirname(os.path.abspath(__file__))
XLSX_PATH = os.path.join(BASE, "base-autorizacoes.xlsx")
DB_PATH   = os.path.join(BASE, "pedidos.db")

# Artefato gerado pelo Excel ao exportar quebras de linha — remove antes de gravar
_XLSX_CR = re.compile(r"_x000D_", re.IGNORECASE)


def _limpar(valor):
    """Remove artefatos _x000D_ de campos de texto do Excel."""
    if isinstance(valor, str):
        return _XLSX_CR.sub("", valor).strip() or None
    return valor


def seed():
    print(f"Lendo {XLSX_PATH} ...")
    df = pd.read_excel(XLSX_PATH, dtype=str)
    df = df.where(pd.notna(df), None)          # NaN → None (NULL no SQLite)

    # Normaliza DATA_INCLUSAO: mantém apenas a parte de data (YYYY-MM-DD)
    if "DATA_INCLUSAO" in df.columns:
        df["DATA_INCLUSAO"] = df["DATA_INCLUSAO"].apply(
            lambda v: v[:10] if isinstance(v, str) and len(v) >= 10 else v
        )

    # Limpa artefatos _x000D_ nos campos de texto
    for col in ("TXT_OBS_EMISSAO", "TXT_OBS_OPERADORA", "NOME_ITEM"):
        if col in df.columns:
            df[col] = df[col].apply(_limpar)

    print(f"  {len(df):,} linhas / {len(df.columns)} colunas")

    conn = sqlite3.connect(DB_PATH)
    cur  = conn.cursor()

    cur.execute("DROP TABLE IF EXISTS pedidos")
    cur.execute("""
        CREATE TABLE pedidos (
            NUM_PEDIDO          TEXT,
            NUM_SEQ_PEDIDO      TEXT,
            NOM_SITUACAO        TEXT,
            NR_BENEFICIARIO     TEXT,
            ITEM_MEDICO         TEXT,
            NOME_ITEM           TEXT,
            DS_SITUACAOITEM     TEXT,
            DS_SITUACAOESPECIAL TEXT,
            COD_PRESTADOR_EXEC  TEXT,
            NOME_PRESTADOR      TEXT,
            DATA_INCLUSAO       TEXT,
            TXT_OBS_EMISSAO     TEXT,
            TXT_OBS_OPERADORA   TEXT
        )
    """)

    # Garante a ordem de colunas esperada pelo INSERT
    colunas = [
        "NUM_PEDIDO", "NUM_SEQ_PEDIDO", "NOM_SITUACAO", "NR_BENEFICIARIO",
        "ITEM_MEDICO", "NOME_ITEM", "DS_SITUACAOITEM", "DS_SITUACAOESPECIAL",
        "COD_PRESTADOR_EXEC", "NOME_PRESTADOR", "DATA_INCLUSAO",
        "TXT_OBS_EMISSAO", "TXT_OBS_OPERADORA",
    ]
    df = df[colunas]

    print("Inserindo registros...")
    cur.executemany(
        "INSERT INTO pedidos VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        df.itertuples(index=False, name=None),
    )

    print("Criando índices...")
    cur.execute("CREATE INDEX idx_beneficiario ON pedidos(NR_BENEFICIARIO)")
    cur.execute("CREATE INDEX idx_pedido ON pedidos(NUM_PEDIDO)")

    conn.commit()
    conn.close()
    print(f"Banco criado: {DB_PATH}  ({os.path.getsize(DB_PATH) / 1024 / 1024:.1f} MB)")


if __name__ == "__main__":
    seed()
