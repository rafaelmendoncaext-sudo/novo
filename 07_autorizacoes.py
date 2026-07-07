"""
07 - Autorizações (Carol / Unimed Nacional)
===========================================
Fluxo turno-a-turno com identificação de beneficiário persistida em sessão.

Mapa de etapas:

    pedir_beneficiario ──► aguardar_beneficiario ──(válido)──► [aguardar_auth] ──► inicio
                                                 └─(3x não encontrado)─► transferido  [G7]

    inicio ──(DB: tem autorizações?)──┐
       │ SIM                          │ NÃO
       ▼                              ▼
    menu_lista                    menu_sem
       │
       ├─ falar   → falar_protocolo → [detalhes + oferecer_reanalise] → transferido  [G3/G6]
       ├─ voltar  → menu (fim — mantém NR_BENEFICIARIO)
       └─ encerrar→ encerrado (fim — limpa NR_BENEFICIARIO)

Gaps implementados:
  G1 – Autenticação por variável cadastral (AUTH_ENABLED=true para ativar)
  G2 – Mensagens ricas por status (obs, itens mistos, prazo RN 623)
  G3 – Fluxo de reanalise após negativa
  G4 – Contexto estruturado no handoff para atendente
  G5 – Detecção de urgência/emergência em qualquer etapa
  G6 – Detalhe por item de autorização (pedidos com múltiplos itens)
  G7 – Beneficiário não encontrado repetidamente → oferta de cadastro
"""

import operator
import os
import re
from datetime import date
from typing import TypedDict, Annotated, List

from langgraph.graph import StateGraph, END
from langgraph.checkpoint.sqlite import SqliteSaver
from langchain_core.messages import SystemMessage, HumanMessage

from common import model
import db as pedidos_db

_CHECKPOINT_DB = os.environ.get("CHECKPOINT_DB", ":memory:")
memory = SqliteSaver.from_conn_string(_CHECKPOINT_DB)

# G1: ativar verificação de identidade (AUTH_ENABLED=true em produção)
AUTH_ENABLED = os.environ.get("AUTH_ENABLED", "false").lower() == "true"

# G5: palavras-chave de urgência/emergência
_URGENCIA_KW = {
    "urgência", "urgente", "emergência", "emergencia", "uti",
    "parto", "internado", "internação urgente", "terapia intensiva",
    "cirurgia de emergência", "cirurgia urgente", "risco de vida",
}


# ---------------------------------------------------------------------------
# Estado
# ---------------------------------------------------------------------------
class AutorizacaoState(TypedDict, total=False):
    mensagem_usuario: str
    etapa: str
    resposta: str
    nr_beneficiario: str
    localidade: str
    procedimento: str
    finalizado: bool
    historico: Annotated[List[str], operator.add]
    pedido_selecionado: str        # NUM_PEDIDO em foco (G3/G6)
    nao_encontrado_count: int      # tentativas falhas de beneficiário (G7)
    auth_tentativas: int           # tentativas de autenticação (G1)
    motivo_reanalise: str          # texto do beneficiário para reanalise (G3)
    dados_cadastrais: str          # CPF/nome capturado no handoff cadastral (E6)


# ---------------------------------------------------------------------------
# Persona e helper LLM
# ---------------------------------------------------------------------------
PERSONA = (
    "Você é a Carol, Agente Virtual da Unimed Nacional, no fluxo de Autorizações. "
    "Converse de forma natural, como uma atendente humana por WhatsApp — responda "
    "exatamente o que foi perguntado, sem oferecer menus ou opções numeradas. "
    "Se o usuário disser 'oi', responda o cumprimento. Se perguntar um status, "
    "informe o status. Não antecipe próximos passos nem liste o que mais pode fazer "
    "a menos que o usuário peça. NUNCA use listas numeradas (1., 2., 3.) nas respostas. "
    "NÃO se reapresente nem cumprimente novamente a cada mensagem."
)


def _redigir(roteiro: str, usar_llm: bool = True) -> str:
    if not usar_llm:
        return roteiro
    try:
        msg = model.invoke([
            SystemMessage(content=PERSONA + (
                " Reescreva a MENSAGEM abaixo para o cliente mantendo EXATAMENTE "
                "os mesmos dados, opções e numeração. Não invente informações.")),
            HumanMessage(content=roteiro),
        ])
        return (msg.content or "").strip() or roteiro
    except Exception:
        return roteiro


# ---------------------------------------------------------------------------
# G5 – Detecção de urgência
# ---------------------------------------------------------------------------
def _verificar_urgencia(texto: str) -> bool:
    t = texto.lower()
    return any(kw in t for kw in _URGENCIA_KW)


# ---------------------------------------------------------------------------
# G2 – Tradução de status e observações
# ---------------------------------------------------------------------------
_STATUS_TRAD = {
    "prorrog/intercor p/ análise": "⏳ Em análise pela operadora",
    "prorrog/intercor em análise": "⏳ Em análise pela operadora",
    "insistência em análise":      "⏳ Em análise — reforço enviado",
    "autorizado":                   "✅ Autorizado",
    "aprovado":                     "✅ Aprovado",
    "liberado":                     "✅ Liberado",
    "negado":                       "❌ Negado pela operadora",
    "em análise":                   "⏳ Em análise",
    "estudo":                       "🔬 Em estudo/análise técnica",
    "pendente":                     "⏳ Aguardando documentação",
    "cancelado":                    "❌ Cancelado",
    "expirado":                     "⚠️ Expirado",
    "em recurso":                   "📝 Em recurso",
    "solicitado":                   "📋 Solicitado — aguardando análise",
    "pedido para análise":          "📋 Aguardando início de análise",
}

# G2: contexto adicional por status (RN 623)
_STATUS_CONTEXTO = {
    "negado":                        "ℹ️ Você pode solicitar reanalise — é seu direito.",
    "estudo":                        "⏱️ Prazo regulatório: até 10 dias úteis (RN 623).",
    "prorrog/intercor p/ análise":   "⏱️ Prazo regulatório: até 10 dias úteis (RN 623).",
    "prorrog/intercor em análise":   "⏱️ Prazo regulatório: até 10 dias úteis (RN 623).",
    "insistência em análise":        "⏱️ Caso ultrapasse o prazo, entre em contato com a ouvidoria.",
    "pendente":                      "📎 Verifique a observação abaixo sobre documentação necessária.",
    "pedido para análise":           "⏱️ Prazo regulatório: até 5 dias úteis para exames simples (RN 623).",
}

# Valores genéricos sem utilidade para o beneficiário
_OBS_SKIP_EXACT = {
    "no próprio registro de inclusão",
    "em próprio registro",
    "z00", "z000",
}

# Prefixos internos a remover do início de cada linha antes de exibir
_OBS_PREFIXO_INTERNO = re.compile(
    r'^(\*{2,}[^:*]*\*{2,}\s*[-–]?\s*|'         # ***TEXTO***
    r'fda\s*[-–]?\s*equipe\s+cae\s*[-–:]\s*|'    # FDA -EQUIPE CAE -
    r'fda\s+\d{8,}\s*[-–]?\s*|'                  # FDA 000036010187 -
    r'equipe\s+cae\s*[-–:]\s*|'                  # EQUIPE CAE:
    r'equipe\s+cae/\s*aud\s*[^:]*:\s*|'          # EQUIPE CAE/ Aud Médica:
    r'parecer\s+médico\s+auditoria\s*:\s*)',      # PARECER MÉDICO AUDITORIA:
    re.IGNORECASE,
)

# Linhas que começam com marcadores puramente internos (descartar inteiro)
_OBS_LINHA_INTERNA = re.compile(
    r'^\*{2,}|^aten(ção|cao):|^obs(\.|ervação)?:|'
    r'^os procedimentos autorizados estão sujeitos|'
    r'^unificar todas as sessões',
    re.IGNORECASE,
)


def _status_legivel(ds_item: str, nom_situacao: str) -> str:
    # DS_SITUACAOITEM (item-level) takes precedence over NOM_SITUACAO (pedido-level)
    for campo in (ds_item, nom_situacao):
        chave = (campo or "").lower().strip()
        if chave in _STATUS_TRAD:
            return _STATUS_TRAD[chave]
    return (ds_item or nom_situacao or "Status não disponível").title()


def _status_contexto(ds_item: str, nom_situacao: str) -> str:
    """Retorna contexto extra (prazo, dicas) para o status, se houver."""
    for campo in (ds_item, nom_situacao):
        chave = (campo or "").lower().strip()
        if chave in _STATUS_CONTEXTO:
            return _STATUS_CONTEXTO[chave]
    return ""


# E3: statuses que indicam item ainda aguardando decisão
_STATUS_EM_ANALISE = {
    "em análise", "estudo",
    "prorrog/intercor p/ análise", "prorrog/intercor em análise",
    "insistência em análise", "pedido para análise",
}


def _alerta_prazo(data_inclusao: str | None, ds_situacaoitem: str) -> str:
    """E3 — alerta quando pedido em análise está próximo ou além do prazo regulatório."""
    if not data_inclusao:
        return ""
    if (ds_situacaoitem or "").lower().strip() not in _STATUS_EM_ANALISE:
        return ""
    try:
        dt = date.fromisoformat(data_inclusao[:10])
        dias = (date.today() - dt).days
    except (ValueError, TypeError):
        return ""
    if dias < 5:
        return ""
    if dias >= 21:
        return (
            f"🚨 *Alerta: {dias} dias em análise.* O prazo máximo regulatório é de 21 dias "
            f"corridos (RN 623). Você tem direito de acionar a ANS (0800 701 9656) ou a ouvidoria."
        )
    if dias >= 10:
        return (
            f"⚠️ *Atenção: {dias} dias em análise.* Para cirurgias e internações o prazo "
            f"regulatório é de até 10 dias úteis (RN 623)."
        )
    return (
        f"⏰ *{dias} dias em análise.* Exames simples têm prazo de até 5 dias úteis (RN 623)."
    )


def _obs_externa(obs_emissao: str | None, obs_operadora: str | None = None) -> str:
    """Extrai conteúdo útil das obs para o beneficiário, filtrando marcações internas."""
    # Prefere TXT_OBS_OPERADORA quando diferente; caso contrário usa TXT_OBS_EMISSAO
    raw = obs_operadora or obs_emissao or ""
    raw = raw.strip()
    if not raw:
        return ""
    if raw.lower() in _OBS_SKIP_EXACT:
        return ""

    linhas: list[str] = []
    for linha in raw.split("\n"):
        linha = linha.strip()
        if not linha:
            continue
        if _OBS_LINHA_INTERNA.match(linha):
            continue
        # Remove prefixo interno mas mantém o restante da linha (pode ter info útil)
        linha = _OBS_PREFIXO_INTERNO.sub("", linha).strip()
        if linha and len(linha) > 5:
            linhas.append(linha)

    return "\n".join(linhas[:5])  # máx 5 linhas para WhatsApp


# ---------------------------------------------------------------------------
# G4 – Contexto de handoff para atendente humano
# ---------------------------------------------------------------------------
def _contexto_handoff(state: AutorizacaoState) -> str:
    nr = state.get("nr_beneficiario", "—")
    pedido = state.get("pedido_selecionado", "")
    motivo = state.get("motivo_reanalise", "")
    dados_cad = state.get("dados_cadastrais", "")
    historico = state.get("historico", [])

    linhas = ["📋 *Resumo do atendimento*", f"Beneficiário: {nr}"]
    if dados_cad:
        linhas.append(f"Dados informados pelo beneficiário: {dados_cad}")
    if pedido:
        linhas.append(f"Pedido em análise: {pedido}")
    if motivo:
        linhas.append(f"Motivo informado: {motivo}")
    eventos = [h for h in historico if not h.startswith("carol:")]
    if eventos:
        linhas.append("Histórico: " + " → ".join(eventos[-4:]))
    return "\n".join(linhas)


# ---------------------------------------------------------------------------
# G1 – Validação de identidade (stub; AUTH_ENABLED=true para ativar)
# ---------------------------------------------------------------------------
def _validar_identidade(nr: str, resposta_usuario: str) -> bool:
    """Valida a identidade do beneficiário com dado cadastral.

    Em produção: consultar tabela de beneficiários com ano de nascimento
    ou outro dado cadastral. Aqui é stub aguardando integração com o TOP.
    """
    # TODO: substituir por query real quando tabela de beneficiários estiver disponível
    return bool(resposta_usuario.strip())


# ---------------------------------------------------------------------------
# Detecção de desvio de intenção
# ---------------------------------------------------------------------------
_DESVIO_KW: dict[str, str] = {
    "encerr":          "encerrado",
    "finaliz":         "encerrado",
    "tchau":           "encerrado",
    "voltar ao menu":  "menu",
    "menu principal":  "menu",
    "início":          "menu",
    "inicio":          "menu",
    "falar sobre":     "menu_lista",
    "ver minha":       "menu_lista",
}

_ETAPAS_INTERMEDIARIAS = {
    "falar_protocolo",
}

# A2: comprimento padrão do NR_BENEFICIARIO (17 dígitos na Unimed Nacional)
_NR_BENEFICIARIO_LEN = 17

def _normalizar_nr(entrada: str) -> list[str]:
    """Retorna candidatos de NR_BENEFICIARIO a tentar no banco, tratados como string.

    Gera variantes com zero-padding para cobrir casos em que o usuário digitou
    o número sem o zero inicial (ex: 8650018043896005 → 08650018043896005).
    Nunca converte para int — preserva zeros à esquerda como texto.
    """
    digits = re.sub(r"\D", "", entrada)
    if not digits:
        return []
    candidatos: list[str] = [digits]
    if len(digits) < _NR_BENEFICIARIO_LEN:
        candidatos.append(digits.zfill(_NR_BENEFICIARIO_LEN))
    # deduplica mantendo ordem de prioridade
    return list(dict.fromkeys(candidatos))


def _detectar_novo_nr(mensagem: str, nr_atual: str) -> str | None:
    """Retorna um novo NR_BENEFICIARIO válido se a mensagem parecer um número
    de carteirinha diferente do atual (≥14 dígitos, existe no banco)."""
    digits = re.sub(r"\D", "", mensagem.strip())
    if len(digits) < 14:
        return None
    for nr in _normalizar_nr(mensagem):
        if nr != nr_atual and pedidos_db.beneficiario_existe(nr):
            return nr
    return None


# A3: frases que indicam que o usuário não tem/não lembra a carteirinha
_SEM_CARTEIRINHA = re.compile(
    r'\b(não\s+lembro|nao\s+lembro|esqueci|não\s+tenho|nao\s+tenho|'
    r'perdi|sem\s+carteirinha|não\s+sei|nao\s+sei|não\s+encontro|'
    r'nao\s+encontro|não\s+acho|nao\s+acho)\b',
    re.IGNORECASE,
)

_SAUDACOES = {
    "oi", "olá", "ola", "oii", "oiii", "oi!", "olá!",
    "bom dia", "boa tarde", "boa noite",
    "hello", "hey", "hi",
}


def _eh_saudacao(texto: str) -> bool:
    t = texto.lower().strip().rstrip("!.,? ")
    return t in _SAUDACOES


def _verificar_desvio(texto: str, etapa: str) -> str | None:
    if etapa not in _ETAPAS_INTERMEDIARIAS:
        return None
    t = texto.lower()
    for kw, destino in _DESVIO_KW.items():
        if kw in t:
            return destino
    prompt = (
        f'O usuário está na etapa "{etapa}" e disse: "{texto}"\n\n'
        "Ele está respondendo normalmente ao que foi pedido, "
        "ou está tentando ir para outra parte do atendimento?\n\n"
        "Se estiver tentando navegar, responda com UMA dessas chaves:\n"
        "  menu           → voltar ao menu principal\n"
        "  encerrado      → encerrar o atendimento\n"
        "  menu_lista     → ver/falar sobre uma autorização existente\n\n"
        "Se for uma resposta normal ao contexto, responda exatamente: continuar"
    )
    try:
        resp = model.invoke([HumanMessage(content=prompt)])
        resultado = (resp.content or "").strip().lower().split()[0]
        if resultado in {"menu", "encerrado", "menu_lista"}:
            return resultado
    except Exception:
        pass
    return None


def _estado_desvio(destino: str, state: AutorizacaoState) -> dict:
    msgs = {
        "menu":       "Claro! Voltando ao menu principal. 👍",
        "encerrado":  "Atendimento encerrado. Obrigada por falar com a Carol! 💚",
        "menu_lista": None,
    }
    base = {
        "etapa":     destino,
        "finalizado": destino in {"menu", "encerrado"},
        "historico": [f"desvio → {destino}"],
    }
    if destino == "encerrado":
        base["nr_beneficiario"] = ""
    texto = msgs.get(destino)
    base["resposta"] = _redigir(texto) if texto else ""
    return base


# ---------------------------------------------------------------------------
# Helpers de menu
# ---------------------------------------------------------------------------
def _keyword_score(texto: str, opcoes: dict[str, str]) -> str:
    tl = texto.lower()
    best_score, best_key = 0, ""
    for key, desc in opcoes.items():
        palavras = [p for p in re.sub(r"[^\w\s]", "", desc.lower()).split() if len(p) >= 4]
        score = sum(1 for p in palavras if p in tl)
        if score > best_score:
            best_score, best_key = score, key
    return best_key if best_score > 0 else ""


def _escolha_menu(texto: str, opcoes: dict[str, str] | None = None) -> str:
    texto = (texto or "").strip()
    m = re.search(r"^[1-9]$", texto)
    if m:
        return m.group(0)
    if not opcoes:
        m = re.search(r"[1-9]", texto)
        return m.group(0) if m else ""
    kw = _keyword_score(texto, opcoes)
    if kw:
        return kw
    lista = "\n".join(f"{k}. {v}" for k, v in opcoes.items())
    prompt = (
        f"O usuário disse: \"{texto}\"\n\n"
        f"Opções disponíveis:\n{lista}\n\n"
        "Responda APENAS com o número da opção que melhor corresponde ao que o "
        "usuário quer. Se nenhuma opção fizer sentido, responda 0."
    )
    try:
        resp = model.invoke([HumanMessage(content=prompt)])
        digito = re.search(r"[0-9]", (resp.content or "").strip())
        return digito.group(0) if digito else ""
    except Exception:
        fallback = _keyword_score(texto, opcoes)
        if fallback:
            return fallback
        m = re.search(r"[1-9]", texto)
        return m.group(0) if m else ""


# ---------------------------------------------------------------------------
# Nós
# ---------------------------------------------------------------------------

def pedir_beneficiario_node(state: AutorizacaoState):
    return {
        "resposta": (
            "Olá! Sou a Carol, assistente virtual da Unimed Nacional 💚\n\n"
            "Para consultar suas autorizações, preciso do número do seu beneficiário. "
            "Você o encontra na frente da carteirinha física ou no app da Unimed."
        ),
        "etapa": "aguardar_beneficiario",
        "historico": ["carol: pede nr_beneficiario"],
    }


def aguardar_beneficiario_node(state: AutorizacaoState):
    """Recebe e valida o NR_BENEFICIARIO.
    A2 – normaliza como string com zero-padding antes de buscar.
    A3 – detecta usuário sem carteirinha e oferece atendente após 1ª instrução.
    G7 – após 2 números não encontrados, oferece suporte ao cadastro.
    """
    entrada = state.get("mensagem_usuario", "").strip()
    el = entrada.lower()

    # G5: urgência pode chegar aqui sem beneficiário identificado
    if _verificar_urgencia(entrada):
        roteiro = (
            "Entendido — situação urgente! 🚨\n\n"
            "Vou te conectar imediatamente com nossa equipe de atendimento.\n\n"
            + _contexto_handoff(state)
        )
        return {
            "resposta": roteiro,
            "etapa": "transferido",
            "finalizado": True,
            "historico": ["URGÊNCIA detectada → transferido imediato"],
        }

    if _eh_saudacao(entrada):
        return {
            "resposta": (
                "Olá! 😊 Para consultar suas autorizações, preciso do número do seu "
                "beneficiário (carteirinha). Você o encontra na frente da carteirinha "
                "física ou no app da Unimed."
            ),
            "etapa": "aguardar_beneficiario",
            "historico": ["carol: saudação → repede nr"],
        }

    # A3: usuário indica que não tem/não lembra a carteirinha
    if _SEM_CARTEIRINHA.search(entrada):
        sem_count = (state.get("nao_encontrado_count") or 0) + 1
        if sem_count >= 2:
            # E6: coleta CPF/nome antes de transferir
            return {
                "resposta": (
                    "Sem problema! Para que nosso atendente possa localizar seu cadastro, "
                    "por favor informe:\n"
                    "• Seu nome completo, ou\n"
                    "• Seu CPF"
                ),
                "etapa": "aguardar_dados_cadastrais",
                "nao_encontrado_count": sem_count,
                "historico": ["A3: sem carteirinha (2ª vez) → pede CPF/nome (E6)"],
            }
        return {
            "resposta": (
                "Você encontra o número do beneficiário:\n"
                "• Na frente da sua carteirinha física\n"
                "• No app da Unimed → aba Carteirinha\n"
                "• Na central de atendimento Unimed\n\n"
                "Se não conseguir encontrar agora, posso te conectar com um atendente "
                "que localiza pelo seu nome ou CPF. Deseja isso ou prefere tentar o número?"
            ),
            "etapa": "aguardar_beneficiario",
            "nao_encontrado_count": sem_count,
            "historico": ["A3: sem carteirinha (1ª vez) → orienta"],
        }

    # A2: trata como string, gera candidatos com zero-padding
    candidatos = _normalizar_nr(entrada)
    if not candidatos:
        return {
            "resposta": (
                "Para consultar suas autorizações, preciso do número do seu beneficiário "
                "(carteirinha). Você encontra esse número:\n"
                "• Na frente da sua carteirinha física\n"
                "• No app da Unimed\n\n"
                "Por favor, informe o número para continuar."
            ),
            "etapa": "aguardar_beneficiario",
            "historico": [f"entrada inválida: {entrada[:30]}"],
        }

    if len(candidatos[0]) < 6:
        return {
            "resposta": (
                "Esse número parece muito curto. O número do beneficiário geralmente "
                "tem 17 dígitos e está na frente da sua carteirinha ou no app da Unimed."
            ),
            "etapa": "aguardar_beneficiario",
            "historico": [f"número muito curto: {candidatos[0]}"],
        }

    # A2: tenta cada candidato (com e sem zero-padding)
    nr_encontrado = None
    for candidato in candidatos:
        if pedidos_db.beneficiario_existe(candidato):
            nr_encontrado = candidato
            break

    if nr_encontrado:
        return {
            "nr_beneficiario": nr_encontrado,
            "etapa": "inicio",
            "resposta": "",
            "nao_encontrado_count": 0,
            "historico": [f"identificado: {nr_encontrado}"],
        }

    # G7: rastreia tentativas com número não encontrado
    count = (state.get("nao_encontrado_count") or 0) + 1
    if count >= 2:
        # E6: coleta CPF/nome antes de transferir
        return {
            "resposta": (
                f"Não localizei o número *{entrada}* em nosso sistema.\n\n"
                "Isso pode ser um problema cadastral. Para que nossa equipe possa "
                "verificar seu cadastro, por favor informe:\n"
                "• Seu nome completo, ou\n"
                "• Seu CPF"
            ),
            "etapa": "aguardar_dados_cadastrais",
            "nao_encontrado_count": count,
            "historico": [f"G7: {count}x não encontrado → pede CPF/nome (E6)"],
        }

    return {
        "resposta": (
            f"Não encontrei o número *{entrada}* na nossa base. "
            "Verifique se digitou todos os dígitos corretamente e tente novamente. "
            "O número completo está na sua carteirinha ou no app da Unimed."
        ),
        "etapa": "aguardar_beneficiario",
        "nao_encontrado_count": count,
        "historico": [f"não encontrado ({count}x): {candidatos[0]}"],
    }


# G1: Verificação de identidade
def aguardar_auth_node(state: AutorizacaoState):
    """Verifica dado cadastral antes de exibir autorizações (G1).

    Ativado por AUTH_ENABLED=true. A validação real depende de integração
    com a tabela de beneficiários do TOP (stub por ora).
    """
    entrada = state.get("mensagem_usuario", "").strip()
    nr = state.get("nr_beneficiario", "")

    # Primeiro turno neste nó: pede o dado de verificação
    if not entrada or state.get("etapa") != "aguardar_auth":
        roteiro = (
            "Para garantir a segurança dos seus dados, preciso confirmar sua identidade.\n\n"
            "Por favor, informe o *ano do seu nascimento* (ex: 1985)."
        )
        return {
            "resposta": roteiro,
            "etapa": "aguardar_auth",
            "auth_tentativas": 0,
            "historico": ["carol: pede verificação de identidade (G1)"],
        }

    if _validar_identidade(nr, entrada):
        return {
            "etapa": "inicio",
            "resposta": "",
            "historico": ["auth: OK"],
        }

    tentativas = (state.get("auth_tentativas") or 0) + 1
    if tentativas >= 3:
        roteiro = (
            "Não consegui confirmar sua identidade após várias tentativas. "
            "Vou te conectar com um atendente para ajudar. 🙏\n\n"
            + _contexto_handoff(state)
        )
        return {
            "resposta": roteiro,
            "etapa": "transferido",
            "finalizado": True,
            "auth_tentativas": tentativas,
            "historico": ["auth: máx tentativas → transferido"],
        }

    return {
        "resposta": (
            f"Não consegui confirmar. Verifique o dado e tente novamente "
            f"({tentativas}/3 tentativas usadas)."
        ),
        "etapa": "aguardar_auth",
        "auth_tentativas": tentativas,
        "historico": [f"auth: falha tentativa {tentativas}"],
    }


def aguardar_dados_cadastrais_node(state: AutorizacaoState):
    """E6 — Captura CPF/nome para enriquecer o handoff em problemas cadastrais."""
    entrada = state.get("mensagem_usuario", "").strip()

    if not entrada or len(entrada) < 3:
        return {
            "resposta": "Para prosseguir, preciso do seu nome completo ou CPF.",
            "etapa": "aguardar_dados_cadastrais",
            "historico": ["carol: entrada vazia (E6)"],
        }

    roteiro = (
        "Obrigado! Vou te conectar agora com nossa equipe de cadastro. 🙏\n\n"
        + _contexto_handoff({**state, "dados_cadastrais": entrada})
    )
    return {
        "resposta": _redigir(roteiro),
        "etapa": "transferido",
        "finalizado": True,
        "dados_cadastrais": entrada,
        "historico": ["E6: dados_cadastrais capturados → transferido"],
    }


def verificacao_node(state: AutorizacaoState):
    """Consulta pedidos e exibe lista com status rico por item (G2/G6)."""
    nr = state.get("nr_beneficiario", "")
    # Detecta novo NR enviado no meio da conversa (ex: após uma transferência)
    novo_nr = _detectar_novo_nr(state.get("mensagem_usuario", ""), nr)
    if novo_nr:
        nr = novo_nr
        state = {**state, "nr_beneficiario": novo_nr,
                 "pedido_selecionado": "", "motivo_reanalise": ""}
    pedidos = pedidos_db.get_pedidos_com_itens(nr)

    if not pedidos:
        roteiro = (
            "Não encontrei autorizações recentes no seu cadastro. "
            "Posso te conectar com um atendente para verificar ou abrir uma nova solicitação."
        )
        return {
            "resposta": _redigir(roteiro),
            "etapa": "menu_sem",
            "historico": ["carol: sem autorizações"],
        }

    tem_negativa = False
    blocos = []
    for i, p in enumerate(pedidos, 1):
        itens = p["itens"]
        statuses_item = [it["DS_SITUACAOITEM"] or "" for it in itens]
        has_negado = any(s.lower() == "negado" for s in statuses_item)
        has_misto = len(set(s.lower() for s in statuses_item if s)) > 1
        if has_negado:
            tem_negativa = True

        if len(itens) == 1:
            item = itens[0]
            status = _status_legivel(item["DS_SITUACAOITEM"], p["NOM_SITUACAO"])
            ctx = _status_contexto(item["DS_SITUACAOITEM"], p["NOM_SITUACAO"])
            obs = _obs_externa(p.get("TXT_OBS_EMISSAO"), p.get("TXT_OBS_OPERADORA"))
            cod = item.get("ITEM_MEDICO") or ""
            nome_item = item["NOME_ITEM"] or ""
            alerta = _alerta_prazo(p.get("DATA_INCLUSAO"), item["DS_SITUACAOITEM"])
            linhas_bloco = [
                f"*{i}. Pedido {p['NUM_PEDIDO']}*",
                f"   Procedimento: {nome_item}" + (f" (Cód. {cod})" if cod else ""),
                f"   Status: {status}",
                f"   Prestador: {p['NOME_PRESTADOR']}",
            ]
            if ctx:
                linhas_bloco.append(f"   {ctx}")
            if alerta:
                linhas_bloco.append(f"   {alerta}")
            if obs:
                linhas_bloco.append(f"   📝 {obs}")
        else:
            # G6: pedido com múltiplos itens — resumo com indicador de detalhe
            aprovados = sum(1 for s in statuses_item if s.lower() in {"autorizado", "aprovado", "liberado"})
            negados = sum(1 for s in statuses_item if s.lower() == "negado")
            em_analise = len(itens) - aprovados - negados

            partes = []
            if aprovados:
                partes.append(f"✅ {aprovados} autorizado(s)")
            if negados:
                partes.append(f"❌ {negados} negado(s)")
            if em_analise:
                partes.append(f"⏳ {em_analise} em análise")
            resumo_itens = " | ".join(partes) if partes else _status_legivel("", p["NOM_SITUACAO"])

            # E3: alerta de prazo para itens em análise no pedido misto
            alerta_multi = ""
            if em_analise:
                analise_item = next(
                    (it for it in itens if (it["DS_SITUACAOITEM"] or "").lower().strip()
                     in _STATUS_EM_ANALISE), None
                )
                if analise_item:
                    alerta_multi = _alerta_prazo(p.get("DATA_INCLUSAO"), analise_item["DS_SITUACAOITEM"])

            linhas_bloco = [
                f"*{i}. Pedido {p['NUM_PEDIDO']}*  ({len(itens)} itens)",
                f"   Resultado: {resumo_itens}",
                f"   Prestador: {p['NOME_PRESTADOR']}",
            ]
            if alerta_multi:
                linhas_bloco.append(f"   {alerta_multi}")

        blocos.append("\n".join(linhas_bloco))

    linhas = "\n\n".join(blocos)
    dica_reanalise = (
        "\n\n💡 Uma das solicitações foi negada. Posso abrir reanalise para você se quiser."
        if tem_negativa else ""
    )
    roteiro = f"Suas solicitações:{dica_reanalise}\n\n{linhas}"
    resultado = {
        "resposta": _redigir(roteiro),
        "etapa": "menu_lista",
        "historico": [
            f"carol: lista ({len(pedidos)} pedidos, "
            f"negativa={'sim' if tem_negativa else 'não'})"
        ],
    }
    if novo_nr:
        resultado["nr_beneficiario"] = novo_nr
        resultado["pedido_selecionado"] = ""
        resultado["motivo_reanalise"] = ""
    return resultado


# A5: perguntas sobre quantidade/existência de outras autorizações → resposta livre
_PERGUNTA_OUTRAS_AUTZ = re.compile(
    r'\b(mais\s+alguma\s+(autoriza[cç]|solicita[cç]|pedido)|'
    r'outras?\s+(autoriza[cç]|pedido|solicita[cç])|'
    r'mais\s+pedido|só\s+essa\s+autoriza|somente\s+essa\s+autoriza|'
    r'tem\s+mais\s+(autoriza[cç]|pedido|solicita[cç])|'
    r'não\s+tem\s+mais|nao\s+tem\s+mais|só\s+isso|somente\s+isso|'
    r'quantas?\s+(tenho|tem)|todas?\s+(as\s+)?minhas?)\b',
    re.IGNORECASE,
)

# Perguntas conceituais/regulatórias que devem ir direto à resposta livre
_PERGUNTA_CONCEITUAL = re.compile(
    r'^\s*(o que (é|são|significa[m]?|quer dizer)|'
    r'como (funciona[m]?|se faz|é feito|usar|posso usar)|'
    r'(internação|cirurgia|exame|procedimento|consulta)\s+(precisa|requer|necessita|tem que|vai precisar)|'
    r'qual(\.?\s+o|\s+é\s+o)?\s+(prazo|regra|lei|norma|regulament)|'
    r'quando\s+(preciso|devo|tenho\s+que))',
    re.IGNORECASE,
)


def menu_lista_node(state: AutorizacaoState):
    nr = state.get("nr_beneficiario", "")
    mensagem = state.get("mensagem_usuario", "")

    # G5: urgência dentro do menu
    if _verificar_urgencia(mensagem):
        roteiro = (
            "Entendido — situação urgente! 🚨 Vou te conectar imediatamente.\n\n"
            + _contexto_handoff(state)
        )
        return {
            "resposta": roteiro,
            "etapa": "transferido",
            "finalizado": True,
            "historico": ["URGÊNCIA em menu_lista → transferido"],
        }

    # Novo NR_BENEFICIARIO enviado no meio da conversa → troca de beneficiário
    novo_nr = _detectar_novo_nr(mensagem, nr)
    if novo_nr:
        return verificacao_node({**state, "nr_beneficiario": novo_nr,
                                  "pedido_selecionado": "", "motivo_reanalise": ""})

    if _eh_saudacao(mensagem):
        return {"resposta": _redigir("Olá! Como posso ajudar?"), "etapa": "menu_lista",
                "historico": ["carol: saudação em menu_lista"]}

    # A5: pergunta sobre quantidade/existência de outras autorizações → resposta livre (não menu)
    if _PERGUNTA_OUTRAS_AUTZ.search(mensagem):
        pedidos_a5 = pedidos_db.get_pedidos_com_itens(nr)
        n = len(pedidos_a5)
        if n == 1:
            p0 = pedidos_a5[0]
            roteiro = (
                f"Não, essa é a única solicitação registrada no seu cadastro no momento: "
                f"Pedido {p0['NUM_PEDIDO']} — {p0['itens'][0]['NOME_ITEM'] if p0['itens'] else ''}. "
                "Posso explicar o status ou ajudar com mais alguma coisa?"
            )
        else:
            roteiro = (
                f"Sim! Você tem {n} solicitações registradas. "
                "Todas estão listadas acima. Posso detalhar alguma ou ajudar com mais alguma coisa?"
            )
        return {"resposta": _redigir(roteiro), "etapa": "menu_lista",
                "historico": ["carol: pergunta sobre qtd autorizações (A5)"]}

    # Perguntas conceituais/regulatórias → pula o menu, vai direto à resposta livre
    if not _PERGUNTA_CONCEITUAL.match(mensagem):
        op = _escolha_menu(mensagem, {
            "1": "ver detalhe pedido reanalise recurso",
            "2": "voltar ao menu",
            "3": "encerrar",
        })
    else:
        op = ""

    if op == "1":
        pedidos = pedidos_db.get_pedidos_com_itens(nr)
        if len(pedidos) == 1:
            p = pedidos[0]
            # Resolve no mesmo turno para não retornar resposta vazia ao usuário
            return falar_protocolo_node({
                **state,
                "pedido_selecionado": p["NUM_PEDIDO"],
                "mensagem_usuario": p["NUM_PEDIDO"],
            })
        lista = "\n".join(
            f"{i}. Pedido {p['NUM_PEDIDO']} — {p['NOME_PRESTADOR']} ({len(p['itens'])} item(s))"
            for i, p in enumerate(pedidos, 1)
        )
        return {
            "resposta": _redigir(f"Sobre qual solicitação você quer falar?\n{lista}"),
            "etapa": "falar_protocolo",
            "historico": ["carol: pede protocolo"],
        }

    if op == "2":
        return {"resposta": "Certo! Se precisar de algo mais, é só chamar 😊",
                "etapa": "menu", "finalizado": True,
                "historico": ["carol: voltar ao menu"]}

    if op == "3":
        return {"resposta": "Obrigada por falar com a Carol! Até logo 💚",
                "etapa": "encerrado", "finalizado": True,
                "nr_beneficiario": "",
                "historico": ["carol: encerrar"]}

    # Resposta livre
    pedidos = pedidos_db.get_pedidos_com_itens(nr)
    contexto_auts = "\n".join(
        f"Pedido {p['NUM_PEDIDO']}: "
        + ", ".join(
            f"{it['NOME_ITEM']} ({_status_legivel(it['DS_SITUACAOITEM'], p['NOM_SITUACAO'])})"
            for it in p["itens"]
        )
        + f" | Prestador: {p['NOME_PRESTADOR']}"
        for p in pedidos
    )
    prompt_livre = (
        f"O usuário tem as seguintes autorizações:\n{contexto_auts}\n\n"
        f"Pergunta/mensagem do usuário: \"{mensagem}\"\n\n"
        f"Conhecimento regulatório disponível:\n{_CONHECIMENTO_PRAZOS}\n\n"
        "Responda em linguagem simples e natural, como atendente humano. "
        "Se a dúvida for sobre prazo de análise, use o conhecimento regulatório acima e responda diretamente. "
        "Se a dúvida for sobre status, explique claramente. "
        "Não inclua opções numeradas na resposta."
    )
    try:
        resp = model.invoke([SystemMessage(content=PERSONA), HumanMessage(content=prompt_livre)])
        resposta = (resp.content or "").strip() or _fallback_menu_lista(contexto_auts)
    except Exception:
        resposta = _fallback_menu_lista(contexto_auts)

    return {"resposta": resposta, "etapa": "menu_lista",
            "historico": ["carol: resposta livre"]}


# A4/E7: base de conhecimento ANS injetada no prompt livre
_CONHECIMENTO_ANS = """
PRAZOS REGULATÓRIOS — RN 623 DA ANS:
- Urgência/Emergência: atendimento imediato, sem necessidade de autorização prévia.
- Procedimentos ambulatoriais simples (exames, consultas, terapias): até 5 dias úteis.
- Procedimentos cirúrgicos e internações eletivas: até 10 dias úteis.
- Junta Médica (solicitada pela operadora): até 21 dias corridos.
- Prazo descumprido = autorização concedida automaticamente (art. 4º RN 623).
- Para acionar a ANS: 0800 701 9656 ou app Meu Plano de Saúde.

AUTORIZAÇÃO PRÉVIA (GUIA SADT / INTERNAÇÃO):
- É a aprovação da operadora antes de realizar um procedimento eletivo.
- Necessária para: internações, cirurgias, quimio/radioterapia, exames complexos.
- Urgência e emergência NÃO precisam de autorização prévia — atendimento imediato garantido.
- Consultas e exames de rotina podem ser isentos conforme o plano.

JUNTA MÉDICA:
- Convocada quando há divergência entre médico assistente e auditor da operadora.
- Composição: médico assistente + médico auditor + médico desempatador (escolhido em comum acordo).
- Prazo: reunião em até 21 dias corridos; custo pago pela operadora.

REANALISE / RECURSO DE NEGATIVA:
- Beneficiário tem direito de contestar qualquer negativa.
- Prazo da operadora para responder: até 30 dias.
- Após manutenção da negativa, é possível acionar a ANS.

DUT — DIRETRIZES DE UTILIZAÇÃO DE TECNOLOGIAS:
- Critérios técnicos da ANS que definem quando um procedimento é clinicamente indicado.
- A operadora pode pedir documentação complementar (laudo médico, exames prévios) com base na DUT.
- Laudo que atenda à DUT não pode ser negado por falta de indicação clínica.

INTERCÂMBIO (uso em outra Unimed):
- Válido para urgência e emergência em qualquer cooperativa Unimed do Brasil.
- Para procedimentos eletivos em intercâmbio, verificar cobertura com a Unimed local.

ROL DE PROCEDIMENTOS ANS:
- O plano deve cobrir todos os procedimentos previstos no Rol da ANS vigente.
- Procedimentos fora do Rol podem ser negados; coberturas extras dependem do contrato.
"""
# manter alias para compatibilidade interna
_CONHECIMENTO_PRAZOS = _CONHECIMENTO_ANS


def _fallback_menu_lista(contexto: str) -> str:
    return f"Aqui estão suas autorizações:\n{contexto}"


def menu_sem_node(state: AutorizacaoState):
    # G5: urgência no menu_sem
    mensagem = state.get("mensagem_usuario", "")
    if _verificar_urgencia(mensagem):
        return {
            "resposta": "Entendido — situação urgente! 🚨 Vou te conectar imediatamente.\n\n"
                        + _contexto_handoff(state),
            "etapa": "transferido",
            "finalizado": True,
            "historico": ["URGÊNCIA em menu_sem → transferido"],
        }

    op = _escolha_menu(mensagem, {
        "1": "falar com atendente",
        "2": "encerrar",
    })
    t = mensagem.lower()

    if op == "1" or "solicit" in t or "atendent" in t:
        roteiro = (
            "Vou te conectar com um atendente que poderá verificar suas solicitações "
            "e abrir novas autorizações para você. 🙏\n\n"
            + _contexto_handoff(state)
        )
        return {"resposta": _redigir(roteiro), "etapa": "transferido",
                "finalizado": True, "historico": ["carol: sem→atendente"]}

    if op == "2" or "encerr" in t:
        return {"resposta": "Obrigada por falar com a Carol! Até logo 💚",
                "etapa": "encerrado", "finalizado": True,
                "nr_beneficiario": "",
                "historico": ["carol: sem→encerrar"]}

    return {"resposta": "Posso te conectar com um atendente se precisar de mais ajuda.",
            "etapa": "menu_sem", "historico": ["carol: opção inválida (menu_sem)"]}


def falar_protocolo_node(state: AutorizacaoState):
    """Identifica pedido, exibe itens detalhados e oferece reanalise se negado (G3/G6)."""
    txt = state.get("mensagem_usuario", "")
    nr = state.get("nr_beneficiario", "")

    novo_nr = _detectar_novo_nr(txt, nr)
    if novo_nr:
        return verificacao_node({**state, "nr_beneficiario": novo_nr,
                                  "pedido_selecionado": "", "motivo_reanalise": ""})

    desvio = _verificar_desvio(txt, "falar_protocolo")
    if desvio:
        return _estado_desvio(desvio, state)

    # Se pedido_selecionado já foi definido (caminho de pedido único), usa direto
    pedido_pre = state.get("pedido_selecionado", "")

    # Tenta identificar qual NUM_PEDIDO o usuário mencionou
    pedidos = pedidos_db.get_pedidos_com_itens(nr)
    pedido_escolhido = None

    if pedido_pre and any(p["NUM_PEDIDO"] == pedido_pre for p in pedidos):
        pedido_escolhido = next(p for p in pedidos if p["NUM_PEDIDO"] == pedido_pre)
    else:
        # Tenta casar pelo número digitado
        num_digitado = re.sub(r"\D", "", txt)
        if num_digitado:
            for p in pedidos:
                if p["NUM_PEDIDO"] == num_digitado or p["NUM_PEDIDO"].endswith(num_digitado):
                    pedido_escolhido = p
                    break
        # Tenta casar pelo índice (1, 2, 3...)
        if not pedido_escolhido:
            op = _escolha_menu(txt)
            if op and op.isdigit():
                idx = int(op) - 1
                if 0 <= idx < len(pedidos):
                    pedido_escolhido = pedidos[idx]

    if not pedido_escolhido:
        lista = "\n".join(
            f"{i}. Pedido {p['NUM_PEDIDO']} — {p['NOME_PRESTADOR']}"
            for i, p in enumerate(pedidos, 1)
        )
        return {
            "resposta": _redigir(f"Qual pedido você gostaria de detalhar?\n{lista}"),
            "etapa": "falar_protocolo",
            "historico": ["carol: pedido não identificado, lista novamente"],
        }

    pid = pedido_escolhido["NUM_PEDIDO"]
    itens = pedido_escolhido["itens"]
    has_negado = any(it["DS_SITUACAOITEM"] and it["DS_SITUACAOITEM"].lower() == "negado"
                     for it in itens)

    # G6: detalhes por item com código ANS e status individual (cap 10 para WhatsApp)
    MAX_ITENS_DETALHE = 10
    itens_exibir = itens[:MAX_ITENS_DETALHE]
    blocos_itens = []
    for j, it in enumerate(itens_exibir, 1):
        # DS_SITUACAOITEM é o status do item; NOM_SITUACAO apenas como fallback
        status = _status_legivel(it["DS_SITUACAOITEM"], pedido_escolhido["NOM_SITUACAO"])
        ctx = _status_contexto(it["DS_SITUACAOITEM"], pedido_escolhido["NOM_SITUACAO"])
        alerta = _alerta_prazo(pedido_escolhido.get("DATA_INCLUSAO"), it["DS_SITUACAOITEM"])
        cod = it.get("ITEM_MEDICO") or ""
        nome = it.get("NOME_ITEM") or "Item sem descrição"
        cabecalho = f"  {j}. {nome}" + (f" (Cód. {cod})" if cod else "")
        linha = f"{cabecalho}\n     Status: {status}"
        if ctx:
            linha += f"\n     {ctx}"
        if alerta:
            linha += f"\n     {alerta}"
        blocos_itens.append(linha)

    if len(itens) > MAX_ITENS_DETALHE:
        restantes = len(itens) - MAX_ITENS_DETALHE
        blocos_itens.append(f"\n  _...e mais {restantes} item(s) com o mesmo status._")

    obs = _obs_externa(
        pedido_escolhido.get("TXT_OBS_EMISSAO"),
        pedido_escolhido.get("TXT_OBS_OPERADORA"),
    )

    detalhe = (
        f"*Pedido {pid}*\n"
        f"Prestador: {pedido_escolhido['NOME_PRESTADOR']}\n\n"
        "Itens:\n" + "\n".join(blocos_itens)
    )
    if obs:
        detalhe += f"\n\n📝 Observação:\n{obs}"

    if has_negado:
        # G3: informa negativa e oferece reanalise de forma natural
        roteiro = (
            f"{detalhe}\n\n"
            "Um ou mais itens foram negados. Se quiser, posso abrir um pedido de reanalise — "
            "é um direito seu e o prazo de resposta é de até 7 dias úteis."
        )
        return {
            "resposta": _redigir(roteiro),
            "etapa": "oferecer_reanalise",
            "pedido_selecionado": pid,
            "historico": [f"G3: pedido {pid} negado → oferecer reanalise"],
        }

    # Sem negativa: transfere com contexto (G4)
    roteiro = (
        f"{detalhe}\n\n"
        "Vou te conectar com um atendente para falar sobre este pedido. Aguarde! 🙏\n\n"
        + _contexto_handoff({**state, "pedido_selecionado": pid})
    )
    return {
        "resposta": _redigir(roteiro),
        "etapa": "transferido",
        "finalizado": True,
        "pedido_selecionado": pid,
        "historico": [f"carol: TRANSFERE ATH pedido {pid} (G4)"],
    }


def oferecer_reanalise_node(state: AutorizacaoState):
    """Coleta intenção do beneficiário após negativa e abre reanalise ou transfere (G3)."""
    txt = state.get("mensagem_usuario", "")
    pid = state.get("pedido_selecionado", "")
    nr  = state.get("nr_beneficiario", "")

    novo_nr = _detectar_novo_nr(txt, nr)
    if novo_nr:
        return verificacao_node({**state, "nr_beneficiario": novo_nr,
                                  "pedido_selecionado": "", "motivo_reanalise": ""})

    op = _escolha_menu(txt, {
        "1": "solicitar reanalise recurso pedido negado",
        "2": "falar atendente humano",
        "3": "voltar menu",
    })

    if op == "1":
        # Pede motivo se não tiver, caso contrário finaliza
        motivo = state.get("motivo_reanalise", "")
        if not motivo and len(txt.strip()) > 5 and not txt.strip().isdigit():
            motivo = txt.strip()

        if not motivo:
            return {
                "resposta": (
                    "Para registrar o pedido de reanalise, pode me contar brevemente "
                    "o motivo da sua discordância? (ex: tenho laudo médico, é procedimento coberto, etc.)"
                ),
                "etapa": "oferecer_reanalise",
                "historico": ["carol: pede motivo reanalise"],
            }

        roteiro = (
            f"Pedido de reanalise registrado! ✅\n\n"
            f"Solicitação em pauta: Pedido {pid}\n"
            f"Motivo informado: {motivo}\n\n"
            "Vou te transferir agora para nossa equipe de Ouvidoria, que irá dar continuidade "
            "ao seu caso. O prazo de resposta é de até *7 dias úteis* (RN 623).\n\n"
            + _contexto_handoff({**state, "motivo_reanalise": motivo})
        )
        return {
            "resposta": _redigir(roteiro),
            "etapa": "transferido",
            "finalizado": True,
            "motivo_reanalise": motivo,
            "historico": [f"G3: reanalise aberta pedido {pid}"],
        }

    if op == "2":
        roteiro = (
            "Claro! Vou te conectar com um atendente agora. 🙏\n\n"
            + _contexto_handoff(state)
        )
        return {
            "resposta": _redigir(roteiro),
            "etapa": "transferido",
            "finalizado": True,
            "historico": ["carol: TRANSFERE ATH (de oferecer_reanalise)"],
        }

    if op == "3":
        return {
            "resposta": "Certo! Voltando ao menu. 😊",
            "etapa": "menu",
            "finalizado": True,
            "historico": ["carol: reanalise→voltar menu"],
        }

    # Guarda como motivo caso o usuário tenha escrito diretamente
    if len(txt.strip()) > 5 and not txt.strip().isdigit():
        return {
            "resposta": "Entendido. Posso abrir o pedido de reanalise com essa justificativa. Confirma?",
            "etapa": "oferecer_reanalise",
            "motivo_reanalise": txt.strip(),
            "historico": ["carol: motivo capturado, aguarda confirmação"],
        }

    return {
        "resposta": "Quer que eu abra o pedido de reanalise?",
        "etapa": "oferecer_reanalise",
        "historico": ["carol: aguarda intenção (oferecer_reanalise)"],
    }


# ---------------------------------------------------------------------------
# Roteador
# ---------------------------------------------------------------------------
def roteador_node(state: AutorizacaoState):
    return {}


def decidir_etapa(state: AutorizacaoState) -> str:
    etapa = state.get("etapa") or "inicio"
    nr = state.get("nr_beneficiario", "")

    if not nr:
        if etapa in {"aguardar_beneficiario", "aguardar_dados_cadastrais"}:
            return etapa
        return "pedir_beneficiario"

    if etapa in {"transferido", "encerrado", "menu"}:
        return "inicio"

    return etapa


ETAPAS = {
    "pedir_beneficiario":        "pedir_beneficiario",
    "aguardar_beneficiario":     "aguardar_beneficiario",
    "aguardar_auth":             "aguardar_auth",
    "aguardar_dados_cadastrais": "aguardar_dados_cadastrais",
    "inicio":                    "verificacao",
    "menu_lista":                "menu_lista",
    "menu_sem":                  "menu_sem",
    "falar_protocolo":           "falar_protocolo",
    "oferecer_reanalise":        "oferecer_reanalise",
}

builder = StateGraph(AutorizacaoState)
builder.add_node("roteador",              roteador_node)
builder.add_node("pedir_beneficiario",    pedir_beneficiario_node)
builder.add_node("aguardar_beneficiario", aguardar_beneficiario_node)
builder.add_node("aguardar_auth",         aguardar_auth_node)
builder.add_node("aguardar_dados_cadastrais", aguardar_dados_cadastrais_node)
builder.add_node("verificacao",           verificacao_node)
builder.add_node("menu_lista",            menu_lista_node)
builder.add_node("menu_sem",              menu_sem_node)
builder.add_node("falar_protocolo",       falar_protocolo_node)
builder.add_node("oferecer_reanalise",    oferecer_reanalise_node)


def rota_pos_aguardar(state: AutorizacaoState) -> str:
    """Após validar beneficiário: vai para auth (se habilitado) ou direto para verificação."""
    etapa = state.get("etapa")
    if etapa == "inicio":
        return "aguardar_auth" if AUTH_ENABLED else "verificacao"
    return END


def rota_pos_auth(state: AutorizacaoState) -> str:
    """Após autenticação: vai para verificação se OK, senão aguarda nova tentativa."""
    etapa = state.get("etapa")
    if etapa == "inicio":
        return "verificacao"
    return END


builder.set_entry_point("roteador")
builder.add_conditional_edges("roteador", decidir_etapa, ETAPAS)
builder.add_conditional_edges(
    "aguardar_beneficiario",
    rota_pos_aguardar,
    {"aguardar_auth": "aguardar_auth", "verificacao": "verificacao", END: END},
)
builder.add_conditional_edges(
    "aguardar_auth",
    rota_pos_auth,
    {"verificacao": "verificacao", END: END},
)

for destino in set(ETAPAS.values()) - {"aguardar_beneficiario", "aguardar_auth"}:
    builder.add_edge(destino, END)

graph = builder.compile(checkpointer=memory)


# ---------------------------------------------------------------------------
# API pública
# ---------------------------------------------------------------------------
def responder(mensagem_usuario: str, sessao: str = "default") -> dict:
    cfg = {"configurable": {"thread_id": sessao}}
    return graph.invoke({"mensagem_usuario": mensagem_usuario}, cfg)


if __name__ == "__main__":
    import sys
    NR = sys.argv[1] if len(sys.argv) > 1 else "08650018043896005"

    roteiro = [
        "oi",
        NR,
        "1",
        "1",
    ]
    for i, msg in enumerate(roteiro, 1):
        estado = responder(msg, sessao="teste-cli")
        print("=" * 79)
        print(f"👤 [{i}] {msg}")
        print(f"🤖 Carol [{estado.get('etapa')}]:\n{estado.get('resposta')}\n")
