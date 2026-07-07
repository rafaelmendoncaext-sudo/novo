"""
test_carol.py — Testes de integração da Carol (Unimed Nacional)
===============================================================
Executa conversas reais contra a API e valida respostas.

Uso local:
    pytest test_carol.py -v

No CI (Azure DevOps), configure a variável CAROL_BASE_URL apontando
para o ambiente desejado (develop ou produção).
"""

import os
import pytest
import requests

# URL base configurável por variável de ambiente; padrão = AWS CloudFront
BASE_URL = os.environ.get("CAROL_BASE_URL", "https://d9ka6ukx0w3r3.cloudfront.net").rstrip("/")

TIMEOUT = 30  # segundos por requisição

# NR_BENEFICIARIOs de teste (gerados sinteticamente na base-autorizacoes.xlsx)
NR_AUTORIZADO   = "08654103117521959"  # Pedido 2397227282 — 5 itens autorizados
NR_NEGADO       = "08650783091064162"  # Pedido 2397106106 — 4 itens negados
NR_EM_ANALISE   = "08658652157587849"  # Pedido 2397153341 — 80 itens, em análise
NR_CANCELADO    = "08658551112591769"  # Pedido 2397109529 — 5 itens cancelados
NR_INEXISTENTE  = "00000000000000000"  # Número que não existe no banco


# ── Helpers ───────────────────────────────────────────────────────────────────

class Sessao:
    """Conversa com a Carol mantendo cookies de sessão."""

    def __init__(self):
        self.session = requests.Session()
        self.session.get(BASE_URL, timeout=TIMEOUT)

    def enviar(self, mensagem: str) -> str:
        resp = self.session.post(
            f"{BASE_URL}/chat",
            json={"mensagem": mensagem},
            timeout=TIMEOUT,
        )
        assert resp.status_code == 200, f"HTTP {resp.status_code} para: {mensagem!r}"
        dados = resp.json()
        resposta = dados.get("resposta", "")
        assert resposta, f"Resposta vazia para: {mensagem!r}"
        assert "Desculpe, não consegui processar" not in resposta, (
            f"Fallback de erro retornado para: {mensagem!r}\nResposta: {resposta}"
        )
        return resposta

    def conversar(self, *mensagens: str) -> list[str]:
        return [self.enviar(m) for m in mensagens]


def contem(resposta: str, *palavras: str) -> bool:
    """Verifica se a resposta contém ao menos uma das palavras (case-insensitive)."""
    r = resposta.lower()
    return any(p.lower() in r for p in palavras)


# ── Testes ────────────────────────────────────────────────────────────────────

class TestHealthCheck:
    def test_health_endpoint(self):
        r = requests.get(f"{BASE_URL}/health", timeout=TIMEOUT)
        assert r.status_code == 200
        assert r.json().get("status") == "ok"


class TestSaudacao:
    def test_oi_retorna_saudacao_e_pede_nr(self):
        s = Sessao()
        r = s.enviar("oi")
        assert contem(r, "carol", "unimed", "beneficiário", "carteirinha", "olá", "número")

    def test_bom_dia_retorna_saudacao(self):
        s = Sessao()
        r = s.enviar("bom dia")
        assert len(r) > 10

    def test_saudacao_no_meio_da_conversa(self):
        """Saudação no meio da conversa não deve reiniciar o fluxo."""
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r = s.enviar("oi")
        # Bot já conhece o beneficiário — não deve pedir o NR de novo
        assert contem(r, "ajudar", "olá", "oi", "como")


class TestAutorizado:
    def test_nr_autorizado_exibe_status(self):
        s = Sessao()
        s.enviar("oi")
        r = s.enviar(NR_AUTORIZADO)
        assert contem(r, "autorizado", "pedido", "2397227282")

    def test_pergunta_sobre_status(self):
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r = s.enviar("qual o status dos meus procedimentos?")
        assert contem(r, "autorizado", "pedido", "unimed")

    def test_explica_o_que_significa_autorizado(self):
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r = s.enviar("o que significa autorizado?")
        assert contem(r, "aprovad", "realiz", "agendar", "autorizado")


class TestNegado:
    def test_nr_negado_exibe_negativa(self):
        s = Sessao()
        s.enviar("oi")
        r = s.enviar(NR_NEGADO)
        assert contem(r, "negado", "negad", "reanálise", "reanalise")

    def test_solicitar_detalhes_negado(self):
        s = Sessao()
        s.conversar("oi", NR_NEGADO)
        r = s.enviar("quero entender o que foi negado")
        assert contem(r, "negado", "puericultura", "2397106106")

    def test_abrir_reanalise_pede_motivo(self):
        s = Sessao()
        s.conversar("oi", NR_NEGADO)
        r = s.enviar("quero abrir reanalise")
        assert contem(r, "motivo", "discordância", "laudo", "justificativa", "reanalise")

    def test_reanalise_com_motivo_confirma(self):
        s = Sessao()
        s.conversar("oi", NR_NEGADO, "quero abrir reanalise")
        r = s.enviar("tenho laudo médico indicando o procedimento")
        assert contem(r, "registrado", "reanalise", "7 dias", "ouvidoria", "transferir")


class TestEmAnalise:
    def test_nr_em_analise_exibe_alerta_prazo(self):
        s = Sessao()
        s.enviar("oi")
        r = s.enviar(NR_EM_ANALISE)
        # Pedido com 36 dias em análise deve disparar alerta da RN 623
        assert contem(r, "dias", "análise", "RN 623", "prazo", "ANS", "alerta")

    def test_pergunta_prazo_explica_rn623(self):
        s = Sessao()
        s.conversar("oi", NR_EM_ANALISE)
        r = s.enviar("qual o prazo que a unimed tem para responder?")
        assert contem(r, "dias", "úteis", "ANS", "prazo", "cirúrgico", "ambulatorial")

    def test_acionar_ouvidoria(self):
        s = Sessao()
        s.conversar("oi", NR_EM_ANALISE)
        r = s.enviar("como aciono a ouvidoria?")
        assert contem(r, "atendente", "ouvidoria", "ANS", "0800", "transferir", "conectar")


class TestCancelado:
    def test_nr_cancelado_exibe_status(self):
        s = Sessao()
        s.enviar("oi")
        r = s.enviar(NR_CANCELADO)
        assert contem(r, "cancelado", "pedido", "2397109529")

    def test_pergunta_motivo_cancelamento(self):
        s = Sessao()
        s.conversar("oi", NR_CANCELADO)
        r = s.enviar("por que foi cancelado?")
        assert contem(r, "cancel", "validad", "prazo", "substituíd", "atendente", "motivo")


class TestNrInexistente:
    def test_nr_nao_encontrado_oferece_suporte(self):
        s = Sessao()
        s.enviar("oi")
        r = s.enviar(NR_INEXISTENTE)
        assert contem(r, "encontr", "verificar", "atendente", "cadastro", "número")


class TestTrocaDeNr:
    def test_novo_nr_no_meio_da_conversa(self):
        """Enviar um novo NR durante conversa deve trocar o beneficiário."""
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r_antes = s.enviar("qual o status?")
        assert contem(r_antes, "autorizado", "2397227282")

        # Envia novo NR — deve mostrar autorizações do novo beneficiário
        r_troca = s.enviar(NR_NEGADO)
        assert contem(r_troca, "negado", "2397106106")
        assert "2397227282" not in r_troca  # não deve misturar os dois


class TestPerguntasRegulatorias:
    """Perguntas regulatórias respondidas após o NR ser informado (bot requer NR antes)."""

    def test_autorizacao_previa(self):
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r = s.enviar("o que é autorização prévia?")
        assert contem(r, "aprovação", "operadora", "procedimento", "autorização", "eletivo")

    def test_negativa_sem_justificativa(self):
        s = Sessao()
        s.conversar("oi", NR_NEGADO)
        r = s.enviar("e se a unimed negar sem justificativa?")
        assert contem(r, "justificativa", "contestar", "reanalise", "ANS", "recurso", "negativa")

    def test_prazo_cirurgia(self):
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r = s.enviar("qual o prazo para cirurgia?")
        assert contem(r, "10 dias", "cirúrgic", "úteis", "prazo")

    def test_junta_medica(self):
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r = s.enviar("o que é junta médica?")
        assert contem(r, "junta", "médico", "auditor", "divergência", "21 dias")

    def test_recurso_de_negativa(self):
        s = Sessao()
        s.conversar("oi", NR_NEGADO)
        r = s.enviar("como funciona o recurso de negativa?")
        assert contem(r, "reanalise", "contestar", "prazo", "ANS", "recurso")

    def test_dut(self):
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r = s.enviar("o que é DUT?")
        assert contem(r, "DUT", "diretriz", "utilização", "critério", "ANS", "tecnologia")

    def test_intercambio(self):
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r = s.enviar("posso usar em outra Unimed?")
        assert contem(r, "intercâmbio", "unimed", "outra", "usar")

    def test_internacao_precisa_autorizacao(self):
        """'internado' dispara urgência — testa com phrasing que não aciona o detector."""
        s = Sessao()
        s.conversar("oi", NR_AUTORIZADO)
        r = s.enviar("internação precisa de autorização prévia?")
        assert contem(r, "autorização", "prévia", "internação", "cirurgia", "operadora")
