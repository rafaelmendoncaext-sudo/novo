"""
Acesso ao banco SQLite de pedidos (pedidos.db).
"""
import os
import sqlite3
from typing import List

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pedidos.db")


def _conn():
    return sqlite3.connect(DB_PATH, check_same_thread=False)


def beneficiario_existe(nr: str) -> bool:
    """Retorna True se o NR_BENEFICIARIO constar em qualquer registro."""
    with _conn() as con:
        row = con.execute(
            "SELECT 1 FROM pedidos WHERE NR_BENEFICIARIO = ? LIMIT 1", (nr,)
        ).fetchone()
    return row is not None


def get_autorizacoes(nr: str) -> List[dict]:
    """Retorna um registro por NUM_PEDIDO (último item) para exibição no chat.
    Mantido por compatibilidade; prefira get_pedidos_com_itens para novos usos.
    """
    sql = """
        SELECT
            NUM_PEDIDO,
            NOM_SITUACAO,
            NOME_ITEM,
            DS_SITUACAOITEM,
            NOME_PRESTADOR
        FROM pedidos
        WHERE NR_BENEFICIARIO = ?
        GROUP BY NUM_PEDIDO
        ORDER BY NUM_PEDIDO DESC
        LIMIT 10
    """
    with _conn() as con:
        cur = con.execute(sql, (nr,))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def get_pedidos_com_itens(nr: str) -> List[dict]:
    """Retorna pedidos agrupados com lista de itens individuais (G2/G6).

    Cada entrada tem:
      NUM_PEDIDO, NOM_SITUACAO, NOME_PRESTADOR, DATA_INCLUSAO,
      TXT_OBS_EMISSAO, TXT_OBS_OPERADORA,
      itens: [{ITEM_MEDICO, NOME_ITEM, DS_SITUACAOITEM, DS_SITUACAOESPECIAL}]
    """
    sql = """
        SELECT
            NUM_PEDIDO,
            NOM_SITUACAO,
            ITEM_MEDICO,
            NOME_ITEM,
            DS_SITUACAOITEM,
            DS_SITUACAOESPECIAL,
            NOME_PRESTADOR,
            DATA_INCLUSAO,
            TXT_OBS_EMISSAO,
            TXT_OBS_OPERADORA
        FROM pedidos
        WHERE NR_BENEFICIARIO = ?
        ORDER BY NUM_PEDIDO DESC, CAST(NUM_SEQ_PEDIDO AS INTEGER) ASC
    """
    with _conn() as con:
        cur = con.execute(sql, (nr,))
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]

    pedidos: dict = {}
    for row in rows:
        pid = row["NUM_PEDIDO"]
        if pid not in pedidos:
            pedidos[pid] = {
                "NUM_PEDIDO": pid,
                "NOM_SITUACAO": row["NOM_SITUACAO"],
                "NOME_PRESTADOR": row["NOME_PRESTADOR"],
                "DATA_INCLUSAO": row["DATA_INCLUSAO"],
                "TXT_OBS_EMISSAO": row["TXT_OBS_EMISSAO"],
                "TXT_OBS_OPERADORA": row["TXT_OBS_OPERADORA"],
                "itens": [],
            }
        pedidos[pid]["itens"].append({
            "ITEM_MEDICO": row["ITEM_MEDICO"],
            "NOME_ITEM": row["NOME_ITEM"],
            "DS_SITUACAOITEM": row["DS_SITUACAOITEM"],
            "DS_SITUACAOESPECIAL": row["DS_SITUACAOESPECIAL"],
        })

    return list(pedidos.values())[:10]


def get_itens_pedido(num_pedido: str, nr: str) -> List[dict]:
    """Retorna todos os itens de um pedido específico (para G6 — detalhes)."""
    sql = """
        SELECT ITEM_MEDICO, NOME_ITEM, DS_SITUACAOITEM, DS_SITUACAOESPECIAL,
               TXT_OBS_EMISSAO, TXT_OBS_OPERADORA
        FROM pedidos
        WHERE NUM_PEDIDO = ? AND NR_BENEFICIARIO = ?
        ORDER BY CAST(NUM_SEQ_PEDIDO AS INTEGER)
    """
    with _conn() as con:
        cur = con.execute(sql, (num_pedido, nr))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def get_pedidos_resumo(nr: str) -> List[dict]:
    """Retorna todos os pedidos agrupados por NUM_PEDIDO com contagem de itens."""
    sql = """
        SELECT
            NUM_PEDIDO,
            NOM_SITUACAO,
            COUNT(*) AS QTD_ITENS,
            NOME_PRESTADOR
        FROM pedidos
        WHERE NR_BENEFICIARIO = ?
        GROUP BY NUM_PEDIDO
        ORDER BY NUM_PEDIDO DESC
        LIMIT 10
    """
    with _conn() as con:
        cur = con.execute(sql, (nr,))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]
