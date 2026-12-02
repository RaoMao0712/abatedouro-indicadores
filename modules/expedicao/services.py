"""Servicos de Expedicao, Embalagem e estoques PI/PA."""

from datetime import datetime, timedelta
from decimal import Decimal
import json
import unicodedata

from modules.producao.ciclos_op import fonte_ativa_cursor
from database import DATABASE_URL, conectar, q, transaction
from modules.auth.services import nome_usuario_atual, perfil_atual
from modules.producao.services import buscar_op_por_id, gerar_producao_automatica_setores
from modules.producao.skus_legados import validar_sku_operacional
from modules.expedicao.movimentacoes_canonicas import cte_movimentacoes_expedicao
from modules.expedicao.elegibilidade import avaliar_elegibilidade_expedicao

_CRIAR_BANCO = None
_SCHEMA_EXPEDICAO_INICIALIZADO = False
_SCHEMA_ESTOQUE_PI_PA_INICIALIZADO = False


def configurar_integracoes(criar_banco=None):
    global _CRIAR_BANCO
    _CRIAR_BANCO = criar_banco


def garantir_schema_producao():
    if _CRIAR_BANCO:
        _CRIAR_BANCO()


def criar_tabelas_expedicao():
    """
    Cria a fundacao do modulo de Expedicao.

    Sprint 1.0:
    - Apenas estrutura, listagem e ponto de entrada no menu.
    - Nao baixa estoque.
    - Nao gera venda.
    - Nao interfere na DRE nem no Financeiro.
    """
    global _SCHEMA_EXPEDICAO_INICIALIZADO

    if _SCHEMA_EXPEDICAO_INICIALIZADO:
        return

    conn = conectar()
    cursor = conn.cursor()

    try:
        if DATABASE_URL:
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS expedicoes (
                id SERIAL PRIMARY KEY,
                numero_romaneio TEXT UNIQUE NOT NULL,
                data TEXT NOT NULL,
                tipo_movimentacao TEXT NOT NULL DEFAULT 'TRANSFERENCIA',
                destino TEXT NOT NULL,
                responsavel TEXT,
                observacoes TEXT,
                status TEXT NOT NULL DEFAULT 'Aberto',
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS expedicao_itens (
                id SERIAL PRIMARY KEY,
                expedicao_id INTEGER NOT NULL,
                caixa_id INTEGER,
                op_id INTEGER,
                sku TEXT NOT NULL,
                quantidade_unidades REAL DEFAULT 0,
                quantidade_kg REAL DEFAULT 0,
                ativo INTEGER NOT NULL DEFAULT 1,
                removido_em TEXT,
                removido_por TEXT,
                motivo_remocao TEXT,
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)
            cursor.execute("ALTER TABLE expedicao_itens ADD COLUMN IF NOT EXISTS caixa_id INTEGER")

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS pa_movimentacoes (
                id SERIAL PRIMARY KEY,
                caixa_id INTEGER NOT NULL,
                local_origem_id INTEGER,
                local_destino_id INTEGER,
                tipo TEXT NOT NULL,
                expedicao_id INTEGER,
                usuario TEXT,
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)
        else:
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS expedicoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                numero_romaneio TEXT UNIQUE NOT NULL,
                data TEXT NOT NULL,
                tipo_movimentacao TEXT NOT NULL DEFAULT 'TRANSFERENCIA',
                destino TEXT NOT NULL,
                responsavel TEXT,
                observacoes TEXT,
                status TEXT NOT NULL DEFAULT 'Aberto',
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS expedicao_itens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                expedicao_id INTEGER NOT NULL,
                caixa_id INTEGER,
                op_id INTEGER,
                sku TEXT NOT NULL,
                quantidade_unidades REAL DEFAULT 0,
                quantidade_kg REAL DEFAULT 0,
                ativo INTEGER NOT NULL DEFAULT 1,
                removido_em TEXT,
                removido_por TEXT,
                motivo_remocao TEXT,
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """)
            try:
                cursor.execute("ALTER TABLE expedicao_itens ADD COLUMN caixa_id INTEGER")
            except Exception:
                pass

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS pa_movimentacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                caixa_id INTEGER NOT NULL,
                local_origem_id INTEGER,
                local_destino_id INTEGER,
                tipo TEXT NOT NULL,
                expedicao_id INTEGER,
                usuario TEXT,
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """)

        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_expedicoes_tipo_status_data
        ON expedicoes (tipo_movimentacao, status, data)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_expedicao_itens_expedicao_id
        ON expedicao_itens (expedicao_id)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_expedicao_itens_expedicao_caixa
        ON expedicao_itens (expedicao_id, caixa_id)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_pa_movimentacoes_caixa_data
        ON pa_movimentacoes (caixa_id, criado_em)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_pa_movimentacoes_expedicao_tipo
        ON pa_movimentacoes (expedicao_id, tipo)
        """)

        conn.commit()
        _SCHEMA_EXPEDICAO_INICIALIZADO = True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()



# ============================================================
# ESTOQUE PI / PA - ARQUITETURA RASTREÁVEL
# ============================================================

BANDEJAS_POR_CAIXA = 12
LOCAL_ESTOQUE_ABATEDOURO = "Abatedouro"
LOCAL_ESTOQUE_LSM = "Câmara Fria LSM"


def sku_sem_embalagem_secundaria(sku):
    return (sku or "").strip().lower() == "galinha inteira"


def destino_transferencia_valido(destino):
    texto = (destino or "").strip()
    try:
        if "Ã" in texto or "Â" in texto:
            texto = texto.encode("latin1").decode("utf-8")
    except UnicodeError:
        pass

    texto = "".join(
        caractere
        for caractere in unicodedata.normalize("NFKD", texto)
        if not unicodedata.combining(caractere)
    ).lower()

    return texto == "camara fria lsm"


def obter_local_estoque_id_cursor(cursor, nome):
    cursor.execute(q("""
    SELECT id
    FROM locais_estoque
    WHERE nome = ?
    """), (nome,))
    local = cursor.fetchone()
    if not local:
        raise ValueError(f"Local de estoque nao encontrado: {nome}")
    return local["id"]


def obter_local_abatedouro_id(cursor):
    return obter_local_estoque_id_cursor(cursor, LOCAL_ESTOQUE_ABATEDOURO)


def inicializar_locais_estoque(cursor):
    for nome, tipo in [
        (LOCAL_ESTOQUE_ABATEDOURO, "interno"),
        (LOCAL_ESTOQUE_LSM, "interno"),
    ]:
        cursor.execute(q("""
        INSERT INTO locais_estoque (nome, tipo, ativo)
        SELECT ?, ?, ?
        WHERE NOT EXISTS (
            SELECT 1 FROM locais_estoque WHERE nome = ?
        )
        """), (nome, tipo, "Sim", nome))

    return obter_local_abatedouro_id(cursor)


def criar_tabelas_estoque_pi_pa():
    """
    Cria a estrutura de estoque em duas etapas:

    1) Produto Intermediario (PI)
       - nasce no encerramento da OP;
       - controla bandejas por OP/lote;
       - nenhuma bandeja fica sem vinculo com OP.

    2) Produto Acabado (PA)
       - nasce na Embalagem Secundaria;
       - controla caixas fisicas;
       - permite composicao da caixa por uma ou mais OPs;
       - preparado para integracao futura com balanca, Zebra e leitor.
    """
    global _SCHEMA_ESTOQUE_PI_PA_INICIALIZADO

    if _SCHEMA_ESTOQUE_PI_PA_INICIALIZADO:
        return

    conn = conectar()
    cursor = conn.cursor()

    try:
        if DATABASE_URL:
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS locais_estoque (
                id SERIAL PRIMARY KEY,
                nome TEXT UNIQUE NOT NULL,
                tipo TEXT NOT NULL DEFAULT 'interno',
                ativo TEXT NOT NULL DEFAULT 'Sim',
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS estoque_produto_intermediario (
                id SERIAL PRIMARY KEY,
                data_movimentacao TEXT NOT NULL,
                tipo TEXT NOT NULL,
                op_id INTEGER,
                sku TEXT NOT NULL,
                quantidade_bandejas REAL DEFAULT 0,
                origem TEXT,
                observacoes TEXT,
                caixa_id INTEGER,
                movimento_origem_id INTEGER,
                idempotency_key TEXT,
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS embalagem_primaria_apontamentos (
                id SERIAL PRIMARY KEY,
                op_id INTEGER NOT NULL,
                data_apontamento TEXT NOT NULL,
                sku TEXT NOT NULL,
                quantidade_bandejas REAL DEFAULT 0,
                observacoes TEXT,
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS pa_caixas (
                id SERIAL PRIMARY KEY,
                codigo_caixa TEXT UNIQUE NOT NULL,
                sku TEXT NOT NULL,
                data_fabricacao TEXT,
                data_validade TEXT,
                peso_bruto REAL DEFAULT 0,
                peso_liquido REAL DEFAULT 0,
                quantidade_bandejas REAL DEFAULT 0,
                status TEXT DEFAULT 'Em estoque',
                origem TEXT,
                observacoes TEXT,
                local_estoque_id INTEGER,
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS pa_caixa_composicao (
                id SERIAL PRIMARY KEY,
                caixa_id INTEGER NOT NULL,
                op_id INTEGER NOT NULL,
                quantidade_bandejas REAL DEFAULT 0,
                criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """)
            cursor.execute("ALTER TABLE pa_caixas ADD COLUMN IF NOT EXISTS local_estoque_id INTEGER")
        else:
            cursor.execute("""
            CREATE TABLE IF NOT EXISTS locais_estoque (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT UNIQUE NOT NULL,
                tipo TEXT NOT NULL DEFAULT 'interno',
                ativo TEXT NOT NULL DEFAULT 'Sim',
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS estoque_produto_intermediario (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                data_movimentacao TEXT NOT NULL,
                tipo TEXT NOT NULL,
                op_id INTEGER,
                sku TEXT NOT NULL,
                quantidade_bandejas REAL DEFAULT 0,
                origem TEXT,
                observacoes TEXT,
                caixa_id INTEGER,
                movimento_origem_id INTEGER,
                idempotency_key TEXT,
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS embalagem_primaria_apontamentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                op_id INTEGER NOT NULL,
                data_apontamento TEXT NOT NULL,
                sku TEXT NOT NULL,
                quantidade_bandejas REAL DEFAULT 0,
                observacoes TEXT,
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS pa_caixas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                codigo_caixa TEXT UNIQUE NOT NULL,
                sku TEXT NOT NULL,
                data_fabricacao TEXT,
                data_validade TEXT,
                peso_bruto REAL DEFAULT 0,
                peso_liquido REAL DEFAULT 0,
                quantidade_bandejas REAL DEFAULT 0,
                status TEXT DEFAULT 'Em estoque',
                origem TEXT,
                observacoes TEXT,
                local_estoque_id INTEGER,
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """)

            cursor.execute("""
            CREATE TABLE IF NOT EXISTS pa_caixa_composicao (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                caixa_id INTEGER NOT NULL,
                op_id INTEGER NOT NULL,
                quantidade_bandejas REAL DEFAULT 0,
                criado_em TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """)
            try:
                cursor.execute("ALTER TABLE pa_caixas ADD COLUMN local_estoque_id INTEGER")
            except Exception:
                pass

        for postgres_col, sqlite_col in [
            ("caixa_id INTEGER", "caixa_id INTEGER"),
            ("movimento_origem_id INTEGER", "movimento_origem_id INTEGER"),
            ("idempotency_key TEXT", "idempotency_key TEXT"),
            ("apontamento_origem_id INTEGER", "apontamento_origem_id INTEGER"),
        ]:
            try:
                if DATABASE_URL:
                    cursor.execute(f"ALTER TABLE estoque_produto_intermediario ADD COLUMN IF NOT EXISTS {postgres_col}")
                else:
                    cursor.execute(f"ALTER TABLE estoque_produto_intermediario ADD COLUMN {sqlite_col}")
            except Exception:
                if DATABASE_URL:
                    raise

        for postgres_col, sqlite_col in [
            ("vigente INTEGER NOT NULL DEFAULT 1", "vigente INTEGER NOT NULL DEFAULT 1"),
            ("invalidado_em TIMESTAMP", "invalidado_em TEXT"),
            ("invalidado_por TEXT", "invalidado_por TEXT"),
            ("invalidacao_motivo TEXT", "invalidacao_motivo TEXT"),
        ]:
            try:
                if DATABASE_URL:
                    cursor.execute(
                        f"ALTER TABLE embalagem_primaria_apontamentos ADD COLUMN IF NOT EXISTS {postgres_col}"
                    )
                else:
                    cursor.execute(f"ALTER TABLE embalagem_primaria_apontamentos ADD COLUMN {sqlite_col}")
            except Exception:
                if DATABASE_URL:
                    raise

        local_abatedouro_id = inicializar_locais_estoque(cursor)
        cursor.execute(q("""
        UPDATE pa_caixas
        SET local_estoque_id = ?
        WHERE local_estoque_id IS NULL
           OR local_estoque_id = 0
        """), (local_abatedouro_id,))

        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_pa_caixas_local_status_sku
        ON pa_caixas (local_estoque_id, status, sku)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_pa_caixas_status_local
        ON pa_caixas (status, local_estoque_id)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_estoque_pi_op_sku
        ON estoque_produto_intermediario (op_id, sku)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_primaria_op_vigente
        ON embalagem_primaria_apontamentos (op_id, vigente, id)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_pi_apontamento_origem
        ON estoque_produto_intermediario (apontamento_origem_id, tipo)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_estoque_pi_caixa_tipo
        ON estoque_produto_intermediario (caixa_id, tipo)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_estoque_pi_data_id
        ON estoque_produto_intermediario (data_movimentacao, id)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_pa_composicao_caixa
        ON pa_caixa_composicao (caixa_id)
        """)
        cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_pa_composicao_op
        ON pa_caixa_composicao (op_id)
        """)

        conn.commit()
        _SCHEMA_ESTOQUE_PI_PA_INICIALIZADO = True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def remover_movimentacoes_estoque_pi_por_op(op_id):
    raise ValueError("A remoção física de PI e Embalagem Primária foi desativada. Use a reversão auditável.")


def _validar_primaria_sem_historico(cursor, op_id):
    from modules.producao.ciclos_op import fonte_ativa_cursor, numero_ciclo_posicao_cursor

    if numero_ciclo_posicao_cursor(cursor, op_id) > 1:
        fonte = fonte_ativa_cursor(cursor, "embalagem_primaria_apontamentos")
        cursor.execute(q(f"SELECT id FROM {fonte} vigente WHERE op_id=? AND COALESCE(vigente,1)=1"), (op_id,))
        if not cursor.fetchone() and pi_primaria_liquido_cursor(cursor, op_id) == 0:
            return
        raise ValueError("O ciclo atual já possui apontamento ou saldo de Embalagem Primária.")
    cursor.execute(q("""SELECT CASE WHEN
        EXISTS (SELECT 1 FROM estoque_produto_intermediario WHERE op_id=?)
        OR EXISTS (SELECT 1 FROM embalagem_primaria_apontamentos WHERE op_id=?)
        THEN 1 ELSE 0 END AS possui_historico"""), (op_id, op_id))
    if cursor.fetchone()["possui_historico"]:
        raise ValueError(
            "A OP já possui histórico de PI ou Embalagem Primária. "
            "O relançamento exige um novo ciclo operacional para preservar esses registros."
        )


def op_possui_caixa_pa(op_id):
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT COUNT(*) AS total
    FROM pa_caixa_composicao comp
    INNER JOIN pa_caixas cx ON cx.id = comp.caixa_id
    WHERE comp.op_id = ?
      AND NOT (
          COALESCE(cx.estoque_operacional, 0) = 0
          AND UPPER(COALESCE(cx.status, '')) IN
              ('CANCELADA', 'CANCELADO', 'ESTORNADA', 'ESTORNADO')
          AND UPPER(COALESCE(cx.disponibilidade, '')) IN
              ('CANCELADO', 'ESTORNADO')
      )
    """), (op_id,))

    linha = cursor.fetchone()
    conn.close()

    return float(linha["total"] or 0) > 0


def registrar_entrada_estoque_pi_op(op, unidades_produzidas, origem="Embalagem Primária", observacoes=None):
    criar_tabelas_estoque_pi_pa()

    op_id = op["id"]
    sku = validar_sku_operacional(op["sku"])
    bandejas = float(unidades_produzidas or 0)

    with transaction() as conn:
        cursor = conn.cursor()
        if not DATABASE_URL:
            cursor.execute("BEGIN IMMEDIATE")
        cursor.execute(q("SELECT id FROM ordens_producao WHERE id=?" + (" FOR UPDATE" if DATABASE_URL else "")), (op_id,))
        if not cursor.fetchone():
            raise ValueError("OP não encontrada.")
        _validar_primaria_sem_historico(cursor, op_id)
        cursor.execute(q("""INSERT INTO estoque_produto_intermediario (
            data_movimentacao, tipo, op_id, sku, quantidade_bandejas, origem, observacoes
        ) VALUES (?, ?, ?, ?, ?, ?, ?)"""), (
            op["data"], "ENTRADA_EMBALAGEM_PRIMARIA", op_id, sku, bandejas, origem,
            observacoes or "Entrada automática de PI gerada no apontamento da Embalagem Primária.",
        ))


def calcular_perdas_aves_op(cursor, op_id):
    descartes_vigentes = fonte_ativa_cursor(cursor, "apontamentos_descartes")
    cursor.execute(q(f"""
    SELECT
        COALESCE(SUM(CASE
            WHEN LOWER(COALESCE(categoria, '')) LIKE '%%conden%%' THEN quantidade
            ELSE 0
        END), 0) AS condenacoes,
        COALESCE(SUM(CASE
            WHEN LOWER(COALESCE(categoria, '')) NOT LIKE '%%conden%%'
             AND LOWER(TRIM(COALESCE(motivo, ''))) <> 'morte na gaiola' THEN quantidade
            ELSE 0
        END), 0) AS descartes,
        COALESCE(SUM(CASE
            WHEN LOWER(TRIM(COALESCE(motivo, ''))) = 'morte na gaiola' THEN quantidade
            ELSE 0
        END), 0) AS mortes_na_gaiola
    FROM {descartes_vigentes} vigente
    WHERE op_id = ?
      AND LOWER(unidade) IN ('aves', 'ave', 'unidade', 'unidades')
    """), (op_id,))

    perdas = cursor.fetchone()
    return {
        "condenacoes": float(perdas["condenacoes"] or 0),
        "descartes": float(perdas["descartes"] or 0),
        "mortes_na_gaiola": float(perdas["mortes_na_gaiola"] or 0),
    }


def _decimal(valor):
    return Decimal(str(valor or 0))


def _formatar_decimal(valor):
    texto = format(_decimal(valor), "f")
    texto = texto.rstrip("0").rstrip(".") if "." in texto else texto
    return texto or "0"


def quantidade_maxima_primaria_cursor(cursor, op):
    """Fonte canônica: aves recebidas menos as perdas em aves já reconhecidas."""
    if "quantidade_aves" not in op.keys() or "mortes_antes_pendura" not in op.keys():
        return None, None
    perdas = calcular_perdas_aves_op(cursor, op["id"])
    maxima = (
        _decimal(op["quantidade_aves"])
        - _decimal(op["mortes_antes_pendura"])
        - _decimal(perdas["mortes_na_gaiola"])
        - _decimal(perdas["descartes"])
        - _decimal(perdas["condenacoes"])
    )
    return max(Decimal("0"), maxima), perdas


def pi_primaria_liquido_cursor(cursor, op_id):
    cursor.execute(q("""SELECT COALESCE(SUM(CASE
        WHEN tipo='ENTRADA_EMBALAGEM_PRIMARIA' THEN quantidade_bandejas
        WHEN tipo='SAIDA_REVERSAO_EMBALAGEM_PRIMARIA' THEN -quantidade_bandejas
        ELSE 0 END),0) total
        FROM estoque_produto_intermediario WHERE op_id=?"""), (op_id,))
    return _decimal(cursor.fetchone()["total"])


def validar_limite_apontamento_primaria_cursor(cursor, op, nova_quantidade):
    maxima, perdas = quantidade_maxima_primaria_cursor(cursor, op)
    if maxima is None:
        raise ValueError("A quantidade válida de entrada da OP não pôde ser identificada.")
    ja_apontado = pi_primaria_liquido_cursor(cursor, op["id"])
    nova = _decimal(nova_quantidade)
    if ja_apontado < 0:
        raise ValueError("O PI líquido da Embalagem Primária está negativo; regularize a OP antes de apontar.")
    if ja_apontado + nova > maxima:
        raise ValueError(
            f"Quantidade inválida. A OP possui {_formatar_decimal(maxima)} aves disponíveis para apontamento, "
            f"já possui {_formatar_decimal(ja_apontado)} apontadas e foram informadas {_formatar_decimal(nova)}."
        )
    return {"maxima": maxima, "ja_apontado": ja_apontado, "perdas": perdas}


class DivergenciaBalancoAves(ValueError):
    def __init__(self, saldo, esperado, encontrado):
        super().__init__(
            f"Balanco de aves divergente em {saldo:g} aves. "
            "Revise Embalagem Primaria, descartes, condenacoes ou mortes na gaiola."
        )
        self.dados = {
            "tipo": "BALANCO_AVES", "descricao": str(self), "esperado": esperado,
            "encontrado": encontrado, "diferenca": saldo, "unidade": "aves",
        }


def validar_balanco_aves_op(op, aves_produzidas, perdas):
    aves_vivas = float(op["quantidade_aves"] or 0)
    mortes_na_gaiola = float(op["mortes_antes_pendura"] or 0) + float(perdas["mortes_na_gaiola"] or 0)
    total_fechamento = float(aves_produzidas or 0) + float(perdas["descartes"] or 0) + float(perdas["condenacoes"] or 0) + mortes_na_gaiola
    saldo_aves = aves_vivas - total_fechamento

    if abs(saldo_aves) > 0.0001:
        raise DivergenciaBalancoAves(saldo_aves, aves_vivas, total_fechamento)

    return saldo_aves


def registrar_posicoes_pa_galinha_inteira(cursor, op, pacotes_v1, pacotes_v2, observacoes):
    from modules.producao.ciclos_op import numero_ciclo_posicao_cursor

    data_fabricacao = op["data"] or datetime.now().strftime("%Y-%m-%d")
    data_validade = calcular_validade_padrao(data_fabricacao)
    local_abatedouro_id = obter_local_abatedouro_id(cursor)
    posicoes = []
    ciclo = numero_ciclo_posicao_cursor(cursor, op["id"])
    identificador_op = f"{int(op['id']):05d}" if ciclo == 1 else f"{int(op['id']):05d}-C{ciclo}"
    for variacao, quantidade_pacotes, galinhas_por_pacote in (
        ("V1", int(pacotes_v1), 1),
        ("V2", int(pacotes_v2), 2),
    ):
        if quantidade_pacotes <= 0:
            continue
        quantidade_galinhas = quantidade_pacotes * galinhas_por_pacote
        codigo_lote = f"GI-PCT-OP-{identificador_op}-{variacao}"
        apresentacao = (
            "Pacote com 1 galinha inteira"
            if galinhas_por_pacote == 1
            else "Pacote com 2 galinhas inteiras"
        )
        parametros = (
            codigo_lote,
            validar_sku_operacional(op["sku"]),
            data_fabricacao,
            data_validade,
            "Em estoque",
            "Embalagem Primaria",
            observacoes or apresentacao,
            local_abatedouro_id,
            "PACOTE",
            apresentacao,
            galinhas_por_pacote,
            quantidade_pacotes,
            quantidade_galinhas,
        )
        sql = """
        INSERT INTO pa_caixas (
            codigo_caixa, sku, data_fabricacao, data_validade,
            peso_bruto, peso_liquido, peso_tara, quantidade_bandejas,
            status, origem, observacoes, local_estoque_id,
            unidade_estoque, apresentacao, galinhas_por_pacote,
            quantidade_pacotes, quantidade_galinhas,
            quantidade_pacotes_reservados
        ) VALUES (?, ?, ?, ?, NULL, NULL, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
        """
        if DATABASE_URL:
            cursor.execute(q(sql + " RETURNING id"), parametros)
            posicao_id = cursor.fetchone()["id"]
        else:
            cursor.execute(q(sql), parametros)
            posicao_id = cursor.lastrowid
        cursor.execute(q("""
        INSERT INTO pa_caixa_composicao (
            caixa_id, op_id, quantidade_bandejas
        ) VALUES (?, ?, ?)
        """), (posicao_id, op["id"], quantidade_galinhas))
        posicoes.append({
            "id": posicao_id,
            "codigo": codigo_lote,
            "variacao": variacao,
            "quantidade_galinhas": quantidade_galinhas,
        })
    return posicoes


def registrar_apontamento_embalagem_primaria(
    op,
    quantidade_bandejas,
    observacoes="",
    kg_produzidos=None,
    pacotes_1_ave=0,
    pacotes_2_aves=0,
    checkpoint=None,
    nao_conformes=None,
    usuario=None,
    perfil=None,
    idempotency_key=None,
    versao_esperada=None,
    ip_origem=None,
    request_id=None,
    organizacao_encerramento=None,
    _aprovacao=None,
):
    criar_tabelas_estoque_pi_pa()
    from .estoque_service import (
        criar_tabelas_estoque_confiavel,
        marcar_pa_pendente,
    )

    criar_tabelas_estoque_confiavel()

    if not op:
        raise ValueError("OP não encontrada.")

    sku = validar_sku_operacional(op["sku"])
    if not sku_sem_embalagem_secundaria(sku):
        if op["status"] == "Encerrada":
            raise ValueError("Esta OP já está encerrada.")
        if op_possui_caixa_pa(op["id"]):
            raise ValueError("Esta OP já possui caixas PA vinculadas. Não é possível reapontar a Embalagem Primária.")
    bandejas = float(quantidade_bandejas or 0)
    if bandejas <= 0 and not sku_sem_embalagem_secundaria(sku):
        raise ValueError("Informe uma quantidade válida de bandejas produzidas.")

    if sku_sem_embalagem_secundaria(sku):
        pacotes_1 = parse_numero_form(pacotes_1_ave or 0)
        pacotes_2 = parse_numero_form(pacotes_2_aves or 0)
        if not pacotes_1.is_integer() or not pacotes_2.is_integer():
            raise ValueError("A quantidade de pacotes deve ser inteira.")
        pacotes_1 = int(pacotes_1)
        pacotes_2 = int(pacotes_2)
        aves_embaladas = pacotes_1 + (pacotes_2 * 2)
        unidades_vendaveis = pacotes_1 + pacotes_2

        if aves_embaladas <= 0:
            raise ValueError("Informe separadamente os pacotes V1 e V2 de Galinha Inteira.")

        observacao_final = observacoes or f"Pacotes 1 ave: {pacotes_1:g} | Pacotes 2 aves: {pacotes_2:g}"
        dados_primaria = {
            "pacotes_1_ave": pacotes_1, "pacotes_2_aves": pacotes_2,
            "observacoes": observacao_final, "nao_conformes": nao_conformes,
            "organizacao_encerramento": organizacao_encerramento,
        }

        def preparar_galinha_inteira(cursor, op_bloqueada, _checkpoint_oficial):
            from modules.producao.ciclos_op import numero_ciclo_posicao_cursor

            reiniciada = numero_ciclo_posicao_cursor(cursor, op_bloqueada["id"]) > 1
            filtro_caixa = """AND UPPER(COALESCE(cx.status,'')) NOT IN
                ('CANCELADA','CANCELADO','ESTORNADA','ESTORNADO')""" if reiniciada else ""
            cursor.execute(q(f"""SELECT COUNT(*) total FROM pa_caixa_composicao c
                JOIN pa_caixas cx ON cx.id=c.caixa_id WHERE c.op_id=? {filtro_caixa}"""),
                (op_bloqueada["id"],))
            if int(cursor.fetchone()["total"] or 0):
                raise ValueError(
                    "Esta OP já possui posições PA vinculadas. Não é possível reapontar a Embalagem Primária."
                )
            perdas = calcular_perdas_aves_op(cursor, op_bloqueada["id"])
            try:
                validar_balanco_aves_op(op_bloqueada, aves_embaladas, perdas)
            except DivergenciaBalancoAves as erro:
                if not _aprovacao or erro.dados != _aprovacao["divergencia"]:
                    erro.dados_primaria = dados_primaria
                    raise
            else:
                if _aprovacao:
                    raise ValueError("A divergência mudou. Faça uma nova tentativa de encerramento.")
            _validar_primaria_sem_historico(cursor, op_bloqueada["id"])
            sql_apontamento = """
            INSERT INTO embalagem_primaria_apontamentos (
                op_id, data_apontamento, sku, quantidade_bandejas,
                observacoes, pacotes_v1, pacotes_v2, total_galinhas
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """
            cursor.execute(q(sql_apontamento + (" RETURNING id" if DATABASE_URL else "")), (
                op_bloqueada["id"], op_bloqueada["data"], sku, aves_embaladas,
                observacao_final, pacotes_1, pacotes_2, aves_embaladas,
            ))
            apontamento_id = cursor.fetchone()["id"] if DATABASE_URL else cursor.lastrowid
            cursor.execute(q("""
            INSERT INTO estoque_produto_intermediario (
                data_movimentacao, tipo, op_id, sku, quantidade_bandejas,
                origem, observacoes, apontamento_origem_id
            ) VALUES (?, 'ENTRADA_EMBALAGEM_PRIMARIA', ?, ?, ?, ?, ?, ?)
            """), (
                op_bloqueada["data"], op_bloqueada["id"], sku, aves_embaladas,
                "Embalagem Primaria", observacao_final, apontamento_id,
            ))
            posicoes = registrar_posicoes_pa_galinha_inteira(
                cursor, op_bloqueada, pacotes_1, pacotes_2, observacao_final
            )
            for posicao in posicoes:
                marcar_pa_pendente(cursor, posicao["id"])
                cursor.execute(q("""
                INSERT INTO estoque_produto_intermediario (
                    data_movimentacao, tipo, op_id, sku, quantidade_bandejas,
                    origem, observacoes, caixa_id, idempotency_key
                ) VALUES (?, 'SAIDA_FORMACAO_PA_PRIMARIA', ?, ?, ?, ?, ?, ?, ?)
                """), (
                    op_bloqueada["data"], op_bloqueada["id"], sku,
                    posicao["quantidade_galinhas"], "Embalagem Primaria",
                    f"Aves consumidas na formação da posição PA {posicao['codigo']}.",
                    posicao["id"], f"SAIDA-PA-PRIMARIA-{posicao['id']}",
                ))
            itens_nc = []
            if nao_conformes:
                por_apresentacao = {item.get("apresentacao"): item for item in nao_conformes}
                for posicao in posicoes:
                    cursor.execute(q("SELECT * FROM pa_caixas WHERE id=?"), (posicao["id"],))
                    caixa_posicao = cursor.fetchone()
                    base = por_apresentacao.get(posicao["variacao"])
                    if base:
                        item = dict(base)
                        item.update(
                            caixa_id=posicao["id"], lote=posicao["codigo"],
                            quantidade=caixa_posicao["quantidade_pacotes"], peso=None,
                            unidade="PACOTE", apresentacao=caixa_posicao["apresentacao"],
                        )
                        itens_nc.append(item)
            return {
                "nao_conformes": itens_nc,
                "resultado_extra": {
                    "tipo": "encerramento_primaria",
                    "codigos_lote": [item["codigo"] for item in posicoes],
                    "posicao_ids": [item["id"] for item in posicoes],
                    "aves_embaladas": aves_embaladas,
                    "unidades_vendaveis": unidades_vendaveis,
                    "pacotes_v1": pacotes_1,
                    "pacotes_v2": pacotes_2,
                },
            }

        from modules.producao.operacoes_op import criar_tabelas_operacoes_op
        from .encerramento_op import encerrar_op_oficial
        criar_tabelas_operacoes_op()
        return encerrar_op_oficial(
            op["id"], checkpoint=checkpoint, preparador=preparar_galinha_inteira,
            usuario=usuario, perfil=perfil, idempotency_key=idempotency_key,
            versao_esperada=versao_esperada, ip_origem=ip_origem, request_id=request_id,
            _aprovacao=_aprovacao,
        )
    with transaction() as conn:
        cursor = conn.cursor()
        bloqueio = " FOR UPDATE" if DATABASE_URL else ""
        cursor.execute(q("SELECT * FROM ordens_producao WHERE id=?" + bloqueio), (op["id"],))
        op_bloqueada = cursor.fetchone()
        if not op_bloqueada:
            raise ValueError("OP não encontrada.")
        validar_limite_apontamento_primaria_cursor(cursor, op_bloqueada, bandejas)
        sql_apontamento = """
        INSERT INTO embalagem_primaria_apontamentos (
            op_id,data_apontamento,sku,quantidade_bandejas,observacoes,vigente
        ) VALUES (?, ?, ?, ?, ?, 1)
        """
        cursor.execute(q(sql_apontamento + (" RETURNING id" if DATABASE_URL else "")),
                       (op["id"], op["data"], sku, bandejas, observacoes or ""))
        apontamento_id = cursor.fetchone()["id"] if DATABASE_URL else cursor.lastrowid
        if DATABASE_URL and apontamento_id is None:
            raise RuntimeError("Não foi possível identificar o apontamento criado.")
        cursor.execute(q("""
        INSERT INTO estoque_produto_intermediario (
            data_movimentacao,tipo,op_id,sku,quantidade_bandejas,origem,
            observacoes,apontamento_origem_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """), (
            op["data"], "ENTRADA_EMBALAGEM_PRIMARIA", op["id"], sku, bandejas,
            "Embalagem Primária",
            "PI gerado pelo apontamento da Embalagem Primária. A OP permanece aberta até a validação da Embalagem Secundária.",
            apontamento_id,
        ))
        cursor.execute(q("""UPDATE ordens_producao SET status=? WHERE id=?"""),
                       ("Aguardando Embalagem Secundária", op["id"]))

    return {
        "tipo": "pi",
        "bandejas": bandejas,
    }


def buscar_apontamentos_embalagem_primaria(limite=50):
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT ep.*, op.data AS data_op, op.fornecedor, op.quantidade_aves
    FROM embalagem_primaria_apontamentos ep
    LEFT JOIN ordens_producao op ON op.id = ep.op_id
    ORDER BY ep.id DESC
    LIMIT ?
    """), (limite,))

    linhas = cursor.fetchall()
    conn.close()
    return linhas


def buscar_apontamento_embalagem_primaria_por_op(op_id):
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT ep.*, op.data AS data_op, op.fornecedor, op.quantidade_aves
    FROM embalagem_primaria_apontamentos ep
    LEFT JOIN ordens_producao op ON op.id = ep.op_id
    WHERE ep.op_id = ? AND COALESCE(ep.vigente,1)=1
    ORDER BY ep.id DESC
    LIMIT 1
    """), (op_id,))

    linha = cursor.fetchone()
    conn.close()
    return linha


def buscar_ops_para_embalagem_primaria():
    garantir_schema_producao()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT *
    FROM ordens_producao
    WHERE status <> ?
    ORDER BY data DESC, id DESC
    """), ("Encerrada",))

    ops = cursor.fetchall()
    conn.close()
    return ops


def buscar_saldos_estoque_pi():
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT
        pi.op_id,
        op.data AS data_op,
        pi.sku,
        COALESCE(SUM(
            CASE
                WHEN pi.tipo LIKE 'ENTRADA%' THEN pi.quantidade_bandejas
                WHEN pi.tipo LIKE 'SAIDA%' THEN -pi.quantidade_bandejas
                ELSE pi.quantidade_bandejas
            END
        ), 0) AS saldo_bandejas
    FROM estoque_produto_intermediario pi
    LEFT JOIN ordens_producao op ON op.id = pi.op_id
    WHERE UPPER(COALESCE(op.status, '')) NOT IN ('ESTORNADA', 'ESTORNADO', 'CANCELADA', 'CANCELADO')
    GROUP BY pi.op_id, op.data, pi.sku
    HAVING COALESCE(SUM(
            CASE
                WHEN pi.tipo LIKE 'ENTRADA%' THEN pi.quantidade_bandejas
                WHEN pi.tipo LIKE 'SAIDA%' THEN -pi.quantidade_bandejas
                ELSE pi.quantidade_bandejas
            END
        ), 0) <> 0
    ORDER BY op.data ASC, pi.op_id ASC
    """))

    saldos = cursor.fetchall()
    conn.close()
    return saldos


def buscar_movimentacoes_estoque_pi(limite=50):
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT *
    FROM estoque_produto_intermediario
    ORDER BY data_movimentacao DESC, id DESC
    LIMIT ?
    """), (limite,))

    movimentacoes = cursor.fetchall()
    conn.close()
    return movimentacoes


def buscar_caixas_pa(limite=80):
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT
        cx.*,
        COALESCE(le.nome, ?) AS local_estoque
    FROM pa_caixas cx
    LEFT JOIN locais_estoque le ON le.id = cx.local_estoque_id
    ORDER BY cx.id DESC
    LIMIT ?
    """), (LOCAL_ESTOQUE_ABATEDOURO, limite))

    caixas = cursor.fetchall()
    conn.close()
    return caixas


def buscar_ops_com_saldo_pi():
    return buscar_saldos_estoque_pi()


def gerar_codigo_caixa():
    criar_tabelas_estoque_pi_pa()

    hoje = datetime.now().strftime("%Y%m%d")
    prefixo = f"CX-{hoje}-"

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT codigo_caixa
    FROM pa_caixas
    WHERE codigo_caixa LIKE ?
    ORDER BY codigo_caixa DESC
    LIMIT 1
    """), (f"{prefixo}%",))

    ultima = cursor.fetchone()
    conn.close()

    if not ultima:
        return f"{prefixo}001"

    try:
        sequencia = int(str(ultima["codigo_caixa"]).split("-")[-1]) + 1
    except Exception:
        sequencia = 1

    return f"{prefixo}{sequencia:03d}"


def obter_sku_op(op_id):
    op = buscar_op_por_id(op_id)
    if not op:
        return None
    return validar_sku_operacional(op["sku"])


def registrar_saida_pi_por_caixa(cursor, op_id, sku, bandejas, caixa_id):
    cursor.execute(q("""
    INSERT INTO estoque_produto_intermediario (
        data_movimentacao,
        tipo,
        op_id,
        sku,
        quantidade_bandejas,
        origem,
        observacoes,
        caixa_id,
        idempotency_key
    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """), (
        datetime.now().strftime("%Y-%m-%d"),
        "SAIDA_EMBALAGEM_SECUNDARIA",
        op_id,
        sku,
        str(bandejas or 0),
        "Embalagem Secundária",
        f"Bandejas consumidas na formação da caixa PA #{caixa_id}.",
        caixa_id,
        f"SAIDA-PI-CAIXA-{caixa_id}-OP-{op_id}",
    ))


def parse_numero_form(valor):
    if valor is None:
        return 0.0

    texto = str(valor).strip()
    if not texto:
        return 0.0

    texto = texto.replace(" ", "")
    if "," in texto and "." in texto:
        texto = texto.replace(".", "").replace(",", ".")
    else:
        texto = texto.replace(",", ".")

    try:
        return float(texto)
    except ValueError:
        raise ValueError(f"Valor numérico inválido: {valor}")


def calcular_validade_padrao(data_fabricacao):
    if not data_fabricacao:
        return ""

    try:
        data_base = datetime.strptime(data_fabricacao, "%Y-%m-%d")
        try:
            validade = data_base.replace(year=data_base.year + 1)
        except ValueError:
            validade = data_base + timedelta(days=365)
        return validade.strftime("%Y-%m-%d")
    except Exception:
        return ""


def preparar_composicao_caixa(form):
    op_principal = int(form.get("op_principal") or 0)
    bandejas_principal = parse_numero_form(form.get("bandejas_principal") or 0)
    op_complementar_raw = form.get("op_complementar") or ""
    bandejas_complementar = parse_numero_form(form.get("bandejas_complementar") or 0)

    composicao = []

    if op_principal and bandejas_principal > 0:
        composicao.append((op_principal, bandejas_principal))

    if op_complementar_raw and bandejas_complementar > 0:
        op_complementar = int(op_complementar_raw)
        if op_complementar == op_principal:
            raise ValueError("A OP complementar deve ser diferente da OP principal.")
        composicao.append((op_complementar, bandejas_complementar))

    if not composicao:
        raise ValueError("Informe ao menos uma OP e a quantidade de bandejas utilizadas.")

    total_bandejas = sum(qtd for _, qtd in composicao)

    if total_bandejas <= 0 or total_bandejas > BANDEJAS_POR_CAIXA:
        raise ValueError(f"A caixa deve conter entre 1 e {BANDEJAS_POR_CAIXA} bandejas.")

    skus = {obter_sku_op(op_id) for op_id, _ in composicao}
    skus.discard(None)

    if not skus:
        raise ValueError("Não foi possível identificar o SKU das OPs informadas.")

    if len(skus) > 1:
        raise ValueError("Não é permitido formar uma caixa com SKUs diferentes.")

    return composicao, total_bandejas, list(skus)[0]


def validar_saldo_pi_para_composicoes(composicoes):
    consumo_por_op = {}
    for composicao in composicoes:
        for op_id, qtd in composicao:
            consumo_por_op[op_id] = consumo_por_op.get(op_id, 0) + float(qtd or 0)

    saldos = {int(item["op_id"]): float(item["saldo_bandejas"] or 0) for item in buscar_saldos_estoque_pi()}
    for op_id, qtd_total in consumo_por_op.items():
        saldo_disponivel = saldos.get(op_id, 0)
        if qtd_total > saldo_disponivel:
            raise ValueError(
                f"A OP #{op_id} possui apenas {saldo_disponivel:g} bandejas disponíveis em PI. "
                f"O lançamento tentaria consumir {qtd_total:g}."
            )


def inserir_caixa_pa(cursor, codigo_caixa, sku, data_fabricacao, data_validade, peso_bruto, peso_liquido, total_bandejas, observacoes, composicao):
    from .estoque_service import marcar_pa_pendente

    local_abatedouro_id = obter_local_abatedouro_id(cursor)

    if DATABASE_URL:
        cursor.execute(q("""
        INSERT INTO pa_caixas (
            codigo_caixa,
            sku,
            data_fabricacao,
            data_validade,
            peso_bruto,
            peso_liquido,
            quantidade_bandejas,
            status,
            origem,
            observacoes,
            local_estoque_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """), (
            codigo_caixa,
            sku,
            data_fabricacao or "",
            data_validade or "",
            peso_bruto,
            peso_liquido,
            total_bandejas,
            "Em estoque",
            "Embalagem Secundária",
            observacoes or "",
            local_abatedouro_id
        ))
        caixa_id = cursor.fetchone()["id"]
    else:
        cursor.execute(q("""
        INSERT INTO pa_caixas (
            codigo_caixa,
            sku,
            data_fabricacao,
            data_validade,
            peso_bruto,
            peso_liquido,
            quantidade_bandejas,
            status,
            origem,
            observacoes,
            local_estoque_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """), (
            codigo_caixa,
            sku,
            data_fabricacao or "",
            data_validade or "",
            peso_bruto,
            peso_liquido,
            total_bandejas,
            "Em estoque",
            "Embalagem Secundária",
            observacoes or "",
            local_abatedouro_id
        ))
        caixa_id = cursor.lastrowid

    for op_id, qtd in composicao:
        cursor.execute(q("""
        INSERT INTO pa_caixa_composicao (
            caixa_id,
            op_id,
            quantidade_bandejas
        ) VALUES (?, ?, ?)
        """), (caixa_id, op_id, qtd))

        registrar_saida_pi_por_caixa(cursor, op_id, sku, qtd, caixa_id)

    cursor.execute(q("""
    UPDATE pa_caixas
    SET peso_tara = ?
    WHERE id = ?
    """), (str(max(0, Decimal(str(peso_bruto)) - Decimal(str(peso_liquido)))), caixa_id))
    marcar_pa_pendente(cursor, caixa_id)
    return caixa_id


def _resultado_requisicao_embalagem(cursor, chave):
    if not chave:
        return None
    cursor.execute(q("SELECT resultado_json FROM embalagem_secundaria_requisicoes WHERE idempotency_key=?"), (chave,))
    linha = cursor.fetchone()
    return json.loads(linha["resultado_json"]) if linha else None


def _validar_chave_requisicao_embalagem(form):
    chave = str(form.get("idempotency_key") or "").strip()
    if not chave:
        raise ValueError("Chave de idempotência obrigatória. Atualize a tela e tente novamente.")
    if len(chave) > 200:
        raise ValueError("Chave de idempotência inválida.")
    return chave


def _resultado_requisicao_embalagem_persistido(chave):
    """Consulta o resultado antes de revalidar saldos alterados pela própria requisição."""
    conn = conectar()
    try:
        cursor = conn.cursor()
        resultado = _resultado_requisicao_embalagem(cursor, chave)
        if resultado:
            cursor.execute(q("""UPDATE embalagem_secundaria_requisicoes
                SET repeticoes=COALESCE(repeticoes,0)+1, ultimo_reenvio_em=?
                WHERE idempotency_key=?"""), (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"), chave,
            ))
            conn.commit()
        return resultado
    finally:
        conn.close()


def _registrar_requisicao_embalagem(cursor, op_id, acao, chave, resultado, usuario):
    if not chave:
        return
    cursor.execute(q("""INSERT INTO embalagem_secundaria_requisicoes(
        op_id,acao,idempotency_key,resultado_json,usuario,criado_em)
        VALUES(?,?,?,?,?,?)"""), (
        op_id, acao, chave, json.dumps(resultado, ensure_ascii=False), usuario,
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    ))


def _validar_lancamento_secundaria_cursor(cursor, consumo_por_op):
    """Bloqueia OP/ledger e revalida estado e saldo imediatamente antes da inclusão."""
    ops = {}
    for op_id in sorted(consumo_por_op):
        bloqueio = " FOR UPDATE" if DATABASE_URL else ""
        cursor.execute(q("SELECT * FROM ordens_producao WHERE id=?" + bloqueio), (op_id,))
        op = cursor.fetchone()
        if not op:
            raise ValueError(f"OP #{op_id} não encontrada.")
        if op["status"] == "Aguardando Embalagem Secundária":
            cursor.execute(q("""SELECT COUNT(DISTINCT cx.id) total
                FROM pa_caixas cx JOIN pa_caixa_composicao comp ON comp.caixa_id=cx.id
                WHERE comp.op_id=? AND UPPER(COALESCE(cx.status,'')) NOT IN
                ('ESTORNADA','ESTORNADO','CANCELADA','CANCELADO')"""), (op_id,))
            caixas_ativas = int(cursor.fetchone()["total"] or 0)
            if caixas_ativas:
                raise ValueError(
                    f"A OP #{op_id} está parcialmente apontada. Use Retomar Embalagem Secundária antes de lançar novas caixas."
                )
            # O primeiro lançamento inicia a etapa secundária. Retomadas com
            # histórico existente continuam exigindo a ação explícita.
            cursor.execute(q("""UPDATE ordens_producao SET status='Aberta'
                WHERE id=? AND status='Aguardando Embalagem Secundária'"""), (op_id,))
            if cursor.rowcount != 1:
                raise ValueError("A OP foi alterada concorrentemente; atualize a tela e tente novamente.")
        elif op["status"] != "Aberta":
            raise ValueError(f"A OP #{op_id} está em situação {op['status']} e não aceita novas caixas.")
        ops[op_id] = op
        if DATABASE_URL:
            cursor.execute(q("""SELECT id FROM estoque_produto_intermediario
                WHERE op_id=? ORDER BY id FOR UPDATE"""), (op_id,))
            cursor.fetchall()
        cursor.execute(q("""SELECT COALESCE(SUM(CASE
            WHEN tipo LIKE 'ENTRADA%%' THEN quantidade_bandejas
            WHEN tipo LIKE 'SAIDA%%' THEN -quantidade_bandejas
            ELSE quantidade_bandejas END),0) saldo
            FROM estoque_produto_intermediario WHERE op_id=?"""), (op_id,))
        saldo = Decimal(str(cursor.fetchone()["saldo"] or 0))
        consumo = Decimal(str(consumo_por_op[op_id] or 0))
        if saldo < 0:
            raise ValueError(f"A OP #{op_id} possui saldo PI negativo ({saldo:g}) e não pode formar PA.")
        maxima, _ = quantidade_maxima_primaria_cursor(cursor, op)
        if maxima is not None:
            pi_primaria = pi_primaria_liquido_cursor(cursor, op_id)
            if pi_primaria > maxima:
                raise ValueError(
                    f"A OP #{op_id} possui {pi_primaria:g} aves apontadas em PI, acima da entrada válida de {maxima:g}."
                )
            cursor.execute(q("""SELECT COUNT(*) total
            FROM embalagem_primaria_apontamentos a
            WHERE a.op_id=? AND COALESCE(a.vigente,1)=0
              AND NOT EXISTS (
                SELECT 1 FROM estoque_produto_intermediario origem
                JOIN estoque_produto_intermediario reversao
                  ON reversao.movimento_origem_id=origem.id
                 AND reversao.tipo='SAIDA_REVERSAO_EMBALAGEM_PRIMARIA'
                WHERE origem.tipo='ENTRADA_EMBALAGEM_PRIMARIA'
                  AND origem.op_id=a.op_id
                  AND (origem.apontamento_origem_id=a.id OR (
                    origem.apontamento_origem_id IS NULL
                    AND origem.sku=a.sku
                    AND origem.quantidade_bandejas=a.quantidade_bandejas
                    AND origem.criado_em=a.criado_em))
              )"""), (op_id,))
            if int(cursor.fetchone()["total"] or 0):
                raise ValueError(
                    f"A OP #{op_id} possui apontamento de Embalagem Primária invalidado sem compensação íntegra."
                )
        if consumo > saldo:
            raise ValueError(
                f"A OP #{op_id} possui apenas {saldo:g} bandejas disponíveis em PI. "
                f"O lançamento tentaria consumir {consumo:g}."
            )
    return ops


def _invalidar_conferencia_por_inclusao(cursor, op_ids):
    for op_id in sorted(set(op_ids)):
        cursor.execute(q("""UPDATE embalagem_secundaria_conferencias
            SET confirmada=0 WHERE op_id=? AND confirmada=1"""), (op_id,))


def _gerar_codigo_caixa_cursor(cursor):
    hoje = datetime.now().strftime("%Y%m%d")
    prefixo = f"CX-{hoje}-"
    bloqueio = " FOR UPDATE" if DATABASE_URL else ""
    cursor.execute(q("""SELECT codigo_caixa FROM pa_caixas
        WHERE codigo_caixa LIKE ? ORDER BY codigo_caixa DESC LIMIT 1""" + bloqueio),
        (f"{prefixo}%",))
    ultima = cursor.fetchone()
    if not ultima:
        return f"{prefixo}001"
    try:
        sequencia = int(str(ultima["codigo_caixa"]).split("-")[-1]) + 1
    except Exception:
        sequencia = 1
    return f"{prefixo}{sequencia:03d}"


def registrar_caixa_pa_manual(form, usuario=None):
    criar_tabelas_estoque_pi_pa()
    from modules.label_printing.services import criar_tabelas_impressao_etiquetas
    criar_tabelas_impressao_etiquetas()
    from .conferencia_embalagem import criar_tabelas_conferencia_embalagem
    criar_tabelas_conferencia_embalagem()

    chave = _validar_chave_requisicao_embalagem(form)
    existente = _resultado_requisicao_embalagem_persistido(chave)
    if existente:
        return existente["codigo_caixa"]

    composicao, total_bandejas, sku = preparar_composicao_caixa(form)
    validar_saldo_pi_para_composicoes([composicao])

    peso_bruto = parse_numero_form(form.get("peso_bruto") or 0)
    peso_liquido_informado = form.get("peso_liquido")
    peso_liquido = (parse_numero_form(peso_liquido_informado)
                    if str(peso_liquido_informado or "").strip() else peso_bruto - 0.5)

    if peso_bruto <= 0:
        raise ValueError("Informe o peso bruto da caixa.")

    if peso_liquido <= 0:
        raise ValueError("O peso líquido calculado precisa ser maior que zero.")
    if peso_liquido > peso_bruto:
        raise ValueError("O peso líquido não pode ser maior que o peso bruto.")

    op_base = buscar_op_por_id(composicao[0][0])
    data_fabricacao = form.get("data_fabricacao") or (op_base["data"] if op_base else "")
    data_validade = form.get("data_validade") or calcular_validade_padrao(data_fabricacao)
    if data_validade != calcular_validade_padrao(data_fabricacao):
        raise ValueError("A validade da Galinha Cortada deve seguir a regra vigente de um ano.")
    codigo_caixa = form.get("codigo_caixa") or None

    with transaction() as conn:
        cursor = conn.cursor()
        existente = _resultado_requisicao_embalagem(cursor, chave)
        if existente:
            return existente["codigo_caixa"]
        consumo_por_op = {}
        for op_id, quantidade in composicao:
            consumo_por_op[op_id] = consumo_por_op.get(op_id, 0) + quantidade
        ops = _validar_lancamento_secundaria_cursor(cursor, consumo_por_op)
        if any(str(op["data"]) != str(data_fabricacao) for op in ops.values()):
            raise ValueError("A data de fabricação deve permanecer igual à data original da OP.")
        codigo_caixa = codigo_caixa or _gerar_codigo_caixa_cursor(cursor)
        caixa_id = inserir_caixa_pa(
            cursor, codigo_caixa, sku, data_fabricacao, data_validade,
            peso_bruto, peso_liquido, total_bandejas,
            form.get("observacoes") or "", composicao
        )
        if usuario:
            cursor.execute(q("UPDATE pa_caixas SET usuario_pesagem=? WHERE id=?"), (usuario, caixa_id))
        from modules.label_printing.services import criar_job_caixa_cursor
        criar_job_caixa_cursor(cursor, caixa_id, solicitado_por=usuario)
        _invalidar_conferencia_por_inclusao(cursor, consumo_por_op)
        _registrar_requisicao_embalagem(
            cursor, composicao[0][0], "INCLUSAO_INDIVIDUAL", chave,
            {"codigo_caixa": codigo_caixa}, usuario,
        )

    return codigo_caixa


def registrar_caixas_pa_lote(form, usuario=None):
    criar_tabelas_estoque_pi_pa()
    from modules.label_printing.services import criar_tabelas_impressao_etiquetas
    criar_tabelas_impressao_etiquetas()
    from .conferencia_embalagem import criar_tabelas_conferencia_embalagem
    criar_tabelas_conferencia_embalagem()

    chave = _validar_chave_requisicao_embalagem(form)
    existente = _resultado_requisicao_embalagem_persistido(chave)
    if existente:
        return existente["codigos"]

    composicao, total_bandejas, sku = preparar_composicao_caixa(form)
    linhas = [linha.strip() for linha in (form.get("pesos_brutos_lote") or "").splitlines() if linha.strip()]

    if not linhas:
        raise ValueError("Informe ao menos um peso bruto no lançamento em lote.")

    pesos_brutos = [parse_numero_form(linha) for linha in linhas]

    linhas_liquidas = [linha.strip() for linha in (form.get("pesos_liquidos_lote") or "").splitlines()]
    if any(linhas_liquidas) and len(linhas_liquidas) != len(pesos_brutos):
        raise ValueError("Informe um peso líquido para cada peso bruto do lote ou deixe o campo vazio.")

    pesos_liquidos = []
    for indice, peso_bruto in enumerate(pesos_brutos):
        if peso_bruto <= 0:
            raise ValueError("Todos os pesos brutos do lote precisam ser maiores que zero.")

        peso_liquido = (parse_numero_form(linhas_liquidas[indice])
                        if any(linhas_liquidas) else peso_bruto - 0.5)

        if peso_liquido <= 0:
            raise ValueError("Todos os pesos líquidos do lote precisam ser maiores que zero.")
        if peso_liquido > peso_bruto:
            raise ValueError("Nenhum peso líquido do lote pode ser maior que o respectivo peso bruto.")
        pesos_liquidos.append(peso_liquido)

    validar_saldo_pi_para_composicoes([composicao for _ in pesos_brutos])

    op_base = buscar_op_por_id(composicao[0][0])
    data_fabricacao = form.get("data_fabricacao") or (op_base["data"] if op_base else "")
    data_validade = form.get("data_validade") or calcular_validade_padrao(data_fabricacao)
    if data_validade != calcular_validade_padrao(data_fabricacao):
        raise ValueError("A validade da Galinha Cortada deve seguir a regra vigente de um ano.")
    observacoes = form.get("observacoes") or "Lançamento em lote na Embalagem Secundária"

    codigos = []

    with transaction() as conn:
        cursor = conn.cursor()
        existente = _resultado_requisicao_embalagem(cursor, chave)
        if existente:
            return existente["codigos"]
        consumo_por_op = {}
        for op_id, quantidade in composicao:
            consumo_por_op[op_id] = consumo_por_op.get(op_id, 0) + quantidade * len(pesos_brutos)
        ops = _validar_lancamento_secundaria_cursor(cursor, consumo_por_op)
        if any(str(op["data"]) != str(data_fabricacao) for op in ops.values()):
            raise ValueError("A data de fabricação deve permanecer igual à data original da OP.")
        primeiro_codigo = _gerar_codigo_caixa_cursor(cursor)
        try:
            prefixo_codigo = "-".join(primeiro_codigo.split("-")[:-1])
            sequencia_codigo = int(primeiro_codigo.split("-")[-1])
        except Exception:
            prefixo_codigo = f"CX-{datetime.now().strftime('%Y%m%d')}"
            sequencia_codigo = 1
        for peso_bruto, peso_liquido in zip(pesos_brutos, pesos_liquidos):
            codigo_caixa = f"{prefixo_codigo}-{sequencia_codigo:03d}"
            sequencia_codigo += 1
            caixa_id = inserir_caixa_pa(
                cursor, codigo_caixa, sku, data_fabricacao, data_validade,
                peso_bruto, peso_liquido, total_bandejas, observacoes, composicao
            )
            if usuario:
                cursor.execute(q("UPDATE pa_caixas SET usuario_pesagem=? WHERE id=?"), (usuario, caixa_id))
            from modules.label_printing.services import criar_job_caixa_cursor
            criar_job_caixa_cursor(cursor, caixa_id, solicitado_por=usuario)
            codigos.append(codigo_caixa)
        _invalidar_conferencia_por_inclusao(cursor, consumo_por_op)
        _registrar_requisicao_embalagem(
            cursor, composicao[0][0], "INCLUSAO_LOTE", chave,
            {"codigos": codigos}, usuario,
        )

    return codigos


def calcular_fechamento_industrial_op(op_id, conn=None):
    """
    Consolida as validações necessárias para finalizar a Embalagem Secundária
    e encerrar oficialmente a OP.

    Regras:
    1) Aves vivas = bandejas apontadas na Embalagem Primária + descartes/condenações + mortes na gaiola.
    2) Todas as bandejas apontadas na Embalagem Primária precisam ter sido pesadas na Embalagem Secundária.
    3) O peso oficial da OP nasce da soma dos pesos líquidos das caixas PA vinculadas à OP.
    """
    garantir_schema_producao()
    criar_tabelas_estoque_pi_pa()

    conexao_propria = conn is None
    conn = conn or conectar()
    cursor = conn.cursor()
    cursor.execute(q("SELECT * FROM ordens_producao WHERE id = ?"), (op_id,))
    op = cursor.fetchone()
    if not op:
        if conexao_propria:
            conn.close()
        raise ValueError("OP não encontrada.")

    bandejas_primaria = float(pi_primaria_liquido_cursor(cursor, op_id))

    cursor.execute(q(f"""
    SELECT
        COALESCE(SUM(CASE
            WHEN LOWER(COALESCE(categoria, '')) LIKE '%%conden%%' THEN quantidade
            ELSE 0
        END), 0) AS condenacoes,
        COALESCE(SUM(CASE
            WHEN LOWER(COALESCE(categoria, '')) NOT LIKE '%%conden%%'
             AND LOWER(TRIM(COALESCE(motivo, ''))) <> 'morte na gaiola' THEN quantidade
            ELSE 0
        END), 0) AS descartes,
        COALESCE(SUM(CASE
            WHEN LOWER(TRIM(COALESCE(motivo, ''))) = 'morte na gaiola' THEN quantidade
            ELSE 0
        END), 0) AS mortes_na_gaiola
    FROM {fonte_ativa_cursor(cursor, 'apontamentos_descartes')} vigente
    WHERE op_id = ?
      AND LOWER(unidade) IN ('aves', 'ave', 'unidade', 'unidades')
    """), (op_id,))
    perdas = cursor.fetchone()
    condenacoes = float(perdas["condenacoes"] or 0)
    descartes = float(perdas["descartes"] or 0)
    mortes_na_gaiola_descartes = float(perdas["mortes_na_gaiola"] or 0)

    cursor.execute(q("""
    SELECT
        COUNT(DISTINCT cx.id) AS caixas,
        COALESCE(SUM(comp.quantidade_bandejas), 0) AS bandejas_consumidas,
        COALESCE(SUM(
            cx.peso_liquido * comp.quantidade_bandejas /
            NULLIF((SELECT SUM(c2.quantidade_bandejas)
                    FROM pa_caixa_composicao c2
                    WHERE c2.caixa_id = comp.caixa_id), 0)
        ), 0) AS peso_liquido_total,
        COALESCE(SUM(
            cx.peso_bruto * comp.quantidade_bandejas /
            NULLIF((SELECT SUM(c2.quantidade_bandejas)
                    FROM pa_caixa_composicao c2
                    WHERE c2.caixa_id = comp.caixa_id), 0)
        ), 0) AS peso_bruto_total
    FROM pa_caixa_composicao comp
    INNER JOIN pa_caixas cx ON cx.id = comp.caixa_id
    WHERE comp.op_id = ?
      AND UPPER(COALESCE(cx.status, '')) NOT IN ('CANCELADA', 'CANCELADO', 'ESTORNADA', 'ESTORNADO')
    """), (op_id,))
    caixas = cursor.fetchone()

    if conexao_propria:
        conn.close()

    aves_vivas = float(op["quantidade_aves"] or 0)
    mortes_antes_pendura = float(op["mortes_antes_pendura"] or 0) + mortes_na_gaiola_descartes
    caixas_qtd = int(caixas["caixas"] or 0)
    bandejas_consumidas = float(caixas["bandejas_consumidas"] or 0)
    peso_liquido_total = float(caixas["peso_liquido_total"] or 0)
    peso_bruto_total = float(caixas["peso_bruto_total"] or 0)

    total_fechamento_aves = bandejas_primaria + descartes + condenacoes + mortes_antes_pendura
    saldo_aves = aves_vivas - total_fechamento_aves
    saldo_pi = bandejas_primaria - bandejas_consumidas

    tolerancia = 0.0001
    aves_ok = abs(saldo_aves) <= tolerancia
    pi_ok = abs(saldo_pi) <= tolerancia
    possui_peso = peso_liquido_total > 0 and caixas_qtd > 0
    pode_encerrar = aves_ok and pi_ok and possui_peso and op["status"] == "Aberta"

    pendencias = []
    if not aves_ok:
        pendencias.append(
            f"Balanço de aves divergente em {saldo_aves:g} aves. Revise Embalagem Primária, descartes, condenações ou mortes na gaiola."
        )
    if not pi_ok:
        if saldo_pi > 0:
            pendencias.append(
                f"Existem {saldo_pi:g} bandejas sem pesagem. Lance uma caixa parcial antes de encerrar."
            )
        else:
            pendencias.append(
                f"A Embalagem Secundária consumiu {-saldo_pi:g} bandejas a mais que o PI produzido. Revise as caixas lançadas."
            )
    if not possui_peso:
        pendencias.append("Nenhuma caixa com peso líquido foi registrada para esta OP.")
    if op["status"] != "Aberta":
        pendencias.append(f"Esta OP está em situação {op['status']} e não pode ser encerrada novamente.")

    return {
        "op": op,
        "aves_vivas": aves_vivas,
        "mortes_antes_pendura": mortes_antes_pendura,
        "bandejas_primaria": bandejas_primaria,
        "descartes": descartes,
        "condenacoes": condenacoes,
        "total_fechamento_aves": total_fechamento_aves,
        "saldo_aves": saldo_aves,
        "aves_ok": aves_ok,
        "caixas": caixas_qtd,
        "bandejas_consumidas": bandejas_consumidas,
        "saldo_pi": saldo_pi,
        "pi_ok": pi_ok,
        "peso_liquido_total": peso_liquido_total,
        "peso_bruto_total": peso_bruto_total,
        "possui_peso": possui_peso,
        "pode_encerrar": pode_encerrar,
        "pendencias": pendencias,
    }


def finalizar_embalagem_secundaria_op(op_id, checkpoint=None, nao_conformes=None,
                                      conferencia_hash=None, exigir_conferencia=False,
                                      usuario=None, perfil=None, idempotency_key=None,
                                      versao_esperada=None, ip_origem=None, request_id=None):
    """Compatibilidade pública para o único serviço oficial de encerramento."""
    from .encerramento_op import encerrar_op_oficial
    from .estoque_service import criar_tabelas_estoque_confiavel

    garantir_schema_producao()
    # Garante o versionamento logico dos apontamentos antes de um eventual
    # reencerramento de OP reaberta.
    from modules.producao.operacoes_op import criar_tabelas_operacoes_op
    criar_tabelas_operacoes_op()
    criar_tabelas_estoque_pi_pa()
    criar_tabelas_estoque_confiavel()
    if exigir_conferencia:
        from .conferencia_embalagem import criar_tabelas_conferencia_embalagem
        criar_tabelas_conferencia_embalagem()
    return encerrar_op_oficial(
        op_id, checkpoint=checkpoint, nao_conformes=nao_conformes,
        conferencia_hash=conferencia_hash, exigir_conferencia=exigir_conferencia,
        usuario=usuario, perfil=perfil, idempotency_key=idempotency_key,
        versao_esperada=versao_esperada, ip_origem=ip_origem, request_id=request_id,
    )


def validar_reset_processamento_op(op_id):
    """
    Valida se a OP pode voltar ao estado anterior à Embalagem Primária.

    Esta rotina não é uma reabertura de OP encerrada. Ela serve para desfazer
    processamento operacional parcial: Embalagem Primária, PI, Embalagem
    Secundária e caixas PA ainda não expedidas.
    """
    garantir_schema_producao()
    criar_tabelas_estoque_pi_pa()

    op = buscar_op_por_id(op_id)
    if not op:
        raise ValueError("OP não encontrada.")

    if (op["status"] or "") == "Encerrada":
        raise ValueError("Esta OP já está encerrada. O reset operacional só é permitido antes do encerramento.")

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT DISTINCT caixa_id
    FROM pa_caixa_composicao
    WHERE op_id = ?
    """), (op_id,))
    caixas_ids = [linha["caixa_id"] for linha in cursor.fetchall()]

    if caixas_ids:
        placeholders = ",".join(["?"] * len(caixas_ids))

        cursor.execute(q(f"""
        SELECT caixa_id, COUNT(DISTINCT op_id) AS total_ops
        FROM pa_caixa_composicao
        WHERE caixa_id IN ({placeholders})
        GROUP BY caixa_id
        HAVING COUNT(DISTINCT op_id) > 1
        """), tuple(caixas_ids))
        caixas_mistas = cursor.fetchall()
        if caixas_mistas:
            conn.close()
            raise ValueError("Não é possível resetar esta OP porque existem caixas mistas vinculadas a outras OPs.")

        cursor.execute(q(f"""
        SELECT codigo_caixa, status
        FROM pa_caixas
        WHERE id IN ({placeholders})
          AND COALESCE(status, '') <> ?
        """), tuple(caixas_ids) + ("Em estoque",))
        caixas_indisponiveis = cursor.fetchall()
        if caixas_indisponiveis:
            conn.close()
            raise ValueError("Não é possível resetar esta OP porque existem caixas que não estão mais em estoque.")

    conn.close()
    return op, caixas_ids


def resetar_processamento_op(op_id, confirmacao):
    """Bloqueia o reset destrutivo legado.

    A implementacao anterior validava em outra conexao e apagava fisicamente
    caixas, composicoes, todo o ledger de PI e a Embalagem Primaria. O endpoint
    foi substituido pelo estorno auditavel em ``estornos_embalagem``.
    """
    raise ValueError(
        "O reset destrutivo foi desativado. Utilize Estornar caixa ou Estornar OP, "
        "com justificativa e feature flag autorizada."
    )


def buscar_resumo_pa_completo():
    """
    Calcula o resumo de Produto Acabado usando a base completa de caixas.

    Importante: a listagem visual de caixas pode continuar limitada, mas os
    cards de saldo não podem depender da lista exibida na tela. Por isso o
    resumo é apurado diretamente em pa_caixas, sem LIMIT.
    """
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT
        COALESCE(COUNT(CASE WHEN status = ? AND condicao='CONFORME' AND disponibilidade='DISPONIVEL' THEN 1 END), 0) AS saldo_pa_caixas,
        COALESCE(SUM(CASE WHEN status = ? AND condicao='CONFORME' AND disponibilidade='DISPONIVEL' THEN quantidade_bandejas ELSE 0 END), 0) AS saldo_pa_bandejas,
        COALESCE(SUM(CASE WHEN status = ? AND condicao='CONFORME' AND disponibilidade='DISPONIVEL' THEN peso_liquido ELSE 0 END), 0) AS saldo_pa_kg,
        COALESCE(COUNT(CASE WHEN condicao='NAO_CONFORME' AND disponibilidade IN ('BLOQUEADO','REPROCESSAMENTO') THEN 1 END), 0) AS pa_bloqueado_caixas,
        COALESCE(SUM(CASE WHEN condicao='NAO_CONFORME' AND disponibilidade IN ('BLOQUEADO','REPROCESSAMENTO') THEN peso_liquido ELSE 0 END), 0) AS pa_bloqueado_kg
    FROM pa_caixas
    WHERE COALESCE(estoque_operacional, 0) = 1
    """), ("Em estoque", "Em estoque", "Em estoque"))

    resumo = cursor.fetchone()
    conn.close()

    return {
        "saldo_pa_caixas": int(resumo["saldo_pa_caixas"] or 0),
        "saldo_pa_bandejas": float(resumo["saldo_pa_bandejas"] or 0),
        "saldo_pa_kg": float(resumo["saldo_pa_kg"] or 0),
        "pa_bloqueado_caixas": int(resumo["pa_bloqueado_caixas"] or 0),
        "pa_bloqueado_kg": float(resumo["pa_bloqueado_kg"] or 0),
    }


def buscar_saldo_pa_por_local():
    """
    Visão física por local baseada em ``pa_caixas``.

    O histórico operacional oficial da Expedição é ``estoque_eventos``.
    """
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT
        COALESCE(le.nome, ?) AS local_estoque,
        cx.sku,
        cx.condicao,
        cx.disponibilidade,
        COALESCE(COUNT(CASE WHEN cx.status = ? THEN 1 END), 0) AS quantidade_caixas,
        COALESCE(SUM(CASE WHEN cx.status = ? THEN cx.peso_liquido ELSE 0 END), 0) AS peso_liquido_total,
        COALESCE(SUM(CASE WHEN cx.status = ? THEN cx.peso_bruto ELSE 0 END), 0) AS peso_bruto_total
    FROM pa_caixas cx
    LEFT JOIN locais_estoque le ON le.id = cx.local_estoque_id
    WHERE COALESCE(cx.estoque_operacional, 0) = 1
    GROUP BY COALESCE(le.nome, ?), cx.sku, cx.condicao, cx.disponibilidade
    ORDER BY local_estoque ASC, cx.sku ASC
    """), (
        LOCAL_ESTOQUE_ABATEDOURO,
        "Em estoque",
        "Em estoque",
        "Em estoque",
        LOCAL_ESTOQUE_ABATEDOURO,
    ))

    saldos = cursor.fetchall()
    conn.close()
    return saldos


def calcular_resumo_estoques_pi_pa(saldos_pi, caixas_pa=None):
    saldo_pi_bandejas = sum(float(item["saldo_bandejas"] or 0) for item in saldos_pi)
    resumo_pa = buscar_resumo_pa_completo()

    return {
        "saldo_pi_bandejas": saldo_pi_bandejas,
        "ops_com_pi": len({item["op_id"] for item in saldos_pi}),
        "saldo_pa_caixas": resumo_pa["saldo_pa_caixas"],
        "saldo_pa_bandejas": resumo_pa["saldo_pa_bandejas"],
        "saldo_pa_kg": resumo_pa["saldo_pa_kg"],
        "pa_bloqueado_caixas": resumo_pa["pa_bloqueado_caixas"],
        "pa_bloqueado_kg": resumo_pa["pa_bloqueado_kg"],
    }


# Compatibilidade temporária com chamadas antigas do Sprint PA-1.
def criar_tabela_estoque_produto_acabado():
    criar_tabelas_estoque_pi_pa()


def remover_movimentacoes_estoque_pa_por_op(op_id):
    remover_movimentacoes_estoque_pi_por_op(op_id)


def registrar_entrada_estoque_pa_op(op, unidades_produzidas, kg_produzidos=None):
    registrar_entrada_estoque_pi_op(op, unidades_produzidas)


def buscar_saldos_estoque_pa():
    return buscar_saldos_estoque_pi()


def buscar_movimentacoes_estoque_pa(limite=50):
    return buscar_movimentacoes_estoque_pi(limite)


def calcular_resumo_estoque_pa(saldos):
    caixas = buscar_caixas_pa()
    return calcular_resumo_estoques_pi_pa(saldos, caixas)


def buscar_expedicoes(data_inicio=None, data_fim=None, status=None, tipo_movimentacao=None,
                      numero=None, cliente_id=None, produto=None, destino=None, pedido_numero=None):
    from .estoque_service import criar_tabelas_estoque_confiavel
    from modules.clientes.services import criar_tabelas_clientes
    from modules.pedidos_venda.services import criar_tabelas_pedidos_venda, resumo_quantidades_pedido

    criar_tabelas_estoque_confiavel()
    criar_tabelas_clientes()
    criar_tabelas_pedidos_venda()
    filtros = []
    parametros = []

    if data_inicio:
        filtros.append("e.data >= ?")
        parametros.append(data_inicio)

    if data_fim:
        filtros.append("e.data <= ?")
        parametros.append(data_fim)

    if status and status != "Todos":
        filtros.append("e.status = ?")
        parametros.append(status)

    if tipo_movimentacao and tipo_movimentacao != "Todos":
        filtros.append("COALESCE(e.tipo_saida,e.tipo_movimentacao) = ?")
        parametros.append(tipo_movimentacao)
    if numero:
        filtros.append("e.numero_romaneio LIKE ?")
        parametros.append(f"%{numero.strip()}%")
    if pedido_numero:
        filtros.append("p.numero LIKE ?")
        parametros.append(f"%{pedido_numero.strip()}%")
    if cliente_id:
        filtros.append("(e.cliente_parceiro_id=? OR EXISTS(SELECT 1 FROM clientes cf WHERE cf.id=e.cliente_id AND cf.parceiro_id=?))")
        parametros.extend((int(cliente_id), int(cliente_id)))
    if destino:
        filtros.append("e.destino LIKE ?")
        parametros.append(f"%{destino.strip()}%")
    if produto:
        filtros.append("EXISTS (SELECT 1 FROM expedicao_itens ip WHERE ip.expedicao_id=e.id AND COALESCE(ip.ativo,1)=1 AND ip.sku LIKE ?)")
        parametros.append(f"%{produto.strip()}%")

    where = ""
    if filtros:
        where = "WHERE " + " AND ".join(filtros)

    conn = conectar()
    cursor = conn.cursor()
    cursor.execute(q(f"""
    SELECT e.*,p.numero AS pedido_venda_numero,p.valor_total_centavos AS pedido_valor_total_centavos,
        (SELECT COALESCE(SUM(pi.quantidade_negociada_mil),0) FROM pedido_venda_itens pi WHERE pi.pedido_id=p.id) AS pedido_quantidade_negociada_mil,
        (SELECT COALESCE(SUM(pa.quantidade_atendida_mil),0) FROM pedido_venda_atendimentos pa WHERE pa.pedido_id=p.id AND pa.status='ENTREGUE') AS pedido_quantidade_entregue_mil,
        c.razao_social AS cliente_nome,c.nome_fantasia AS cliente_fantasia,
        c.documento AS cliente_documento,
        (SELECT COUNT(*) FROM expedicao_itens i WHERE i.expedicao_id = e.id AND COALESCE(i.ativo,1)=1) AS total_itens,
        (SELECT COALESCE(SUM(i.quantidade_unidades), 0) FROM expedicao_itens i WHERE i.expedicao_id = e.id AND COALESCE(i.ativo,1)=1) AS total_unidades,
        (SELECT COALESCE(SUM(i.quantidade_kg), 0) FROM expedicao_itens i WHERE i.expedicao_id = e.id AND COALESCE(i.ativo,1)=1) AS total_kg
    FROM expedicoes e
    LEFT JOIN clientes c ON c.id=e.cliente_id
    LEFT JOIN pedidos_venda p ON p.id=e.pedido_venda_id
    {where}
    ORDER BY e.data DESC, e.id DESC
    """), tuple(parametros))

    expedicoes = []
    resumos_pedido = {}
    for linha in cursor.fetchall():
        item = dict(linha)
        if item.get("cliente_snapshot"):
            snapshot = json.loads(item["cliente_snapshot"])
            item["cliente_nome"] = snapshot.get("razao_social")
            item["cliente_fantasia"] = snapshot.get("nome_fantasia")
            item["cliente_documento"] = snapshot.get("documento")
        pedido_id = item.get("pedido_venda_id")
        if pedido_id:
            if pedido_id not in resumos_pedido:
                resumos_pedido[pedido_id] = resumo_quantidades_pedido(pedido_id)
            item["pedido_quantidades_resumo"] = resumos_pedido[pedido_id]
        expedicoes.append(item)
    conn.close()
    return expedicoes


def calcular_resumo_expedicao(expedicoes):
    total_romaneios = len(expedicoes)
    abertos = sum(1 for item in expedicoes if item["status"] == "Aberto")
    concluidos = sum(1 for item in expedicoes if item["status"] == "Concluído")
    cancelados = sum(1 for item in expedicoes if item["status"] == "Cancelado")
    estornados = sum(1 for item in expedicoes if item["status"] == "Estornado")

    total_unidades = sum(float(item["total_unidades"] or 0) for item in expedicoes)
    total_kg = sum(float(item["total_kg"] or 0) for item in expedicoes)

    return {
        "total_romaneios": total_romaneios,
        "abertos": abertos,
        "concluidos": concluidos,
        "cancelados": cancelados,
        "estornados": estornados,
        "total_unidades": round(total_unidades, 2),
        "total_kg": round(total_kg, 2)
    }


def paginar_expedicoes(expedicoes, pagina=1, por_pagina=25):
    """Pagina apenas a listagem; os cards continuam usando o conjunto filtrado completo."""
    try:
        pagina = max(1, int(pagina or 1))
    except (TypeError, ValueError):
        pagina = 1
    try:
        por_pagina = int(por_pagina or 25)
    except (TypeError, ValueError):
        por_pagina = 25
    if por_pagina not in {10, 25, 50, 100}:
        por_pagina = 25

    total = len(expedicoes)
    paginas = max(1, (total + por_pagina - 1) // por_pagina)
    pagina = min(pagina, paginas)
    inicio = (pagina - 1) * por_pagina
    fim = inicio + por_pagina
    return expedicoes[inicio:fim], {
        "pagina": pagina,
        "por_pagina": por_pagina,
        "total": total,
        "paginas": paginas,
        "tem_anterior": pagina > 1,
        "tem_proxima": pagina < paginas,
    }

def gerar_numero_romaneio(data_romaneio, tipo_movimentacao="TRANSFERENCIA"):
    """
    Gera número sequencial diário do romaneio.
    Formato: ROM-AAAAMMDD-001

    Sprint 1.1:
    - Numeração simples e isolada.
    - Não baixa estoque.
    - Não gera venda.
    - Não interfere em DRE, Financeiro ou Almoxarifado.
    """
    criar_tabelas_expedicao()

    data_base = (data_romaneio or datetime.now().strftime("%Y-%m-%d")).strip()
    prefixo_base = "MZ" if tipo_movimentacao == "HISTORICO_MARCO_ZERO" else "ROM"
    prefixo = prefixo_base + "-" + data_base.replace("-", "")

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT COUNT(*) as total
    FROM expedicoes
    WHERE numero_romaneio LIKE ?
    """), (f"{prefixo}-%",))

    resultado = cursor.fetchone()
    conn.close()

    total = int(resultado["total"] or 0)
    sequencial = total + 1

    return f"{prefixo}-{sequencial:03d}"


def salvar_romaneio_expedicao(form):
    """
    Salva apenas o cabeçalho do romaneio.

    Sprint 1.1:
    - Cria o romaneio em aberto.
    - Tipo fixo: TRANSFERENCIA.
    - Sem itens.
    - Sem baixa de estoque.
    """
    from .estoque_service import (
        TIPOS_ROMANEIO,
        TIPOS_SAIDA,
        DESTINOS_CONTROLADOS,
        criar_tabelas_estoque_confiavel,
        registrar_evento_romaneio,
    )

    criar_tabelas_expedicao()
    criar_tabelas_estoque_confiavel()
    from modules.parceiros.services import (
        PAPEL_CLIENTE, buscar_parceiro, id_legado_do_parceiro,
        migrar_clientes_fornecedores_legados, obter_parceiro_por_papel,
        snapshot_parceiro,
    )

    data_romaneio = (form.get("data") or "").strip()
    tipo_saida = (form.get("tipo_saida") or "").strip()
    tipo_legado = (form.get("tipo_movimentacao") or "").strip()
    if not tipo_saida and not tipo_legado:
        raise ValueError("Tipo de saída é obrigatório.")
    if not tipo_saida and tipo_legado:
        tipo_saida = "TRANSFERENCIA_LSM" if tipo_legado == "TRANSFERENCIA" else None
    if tipo_saida and tipo_saida not in TIPOS_SAIDA:
        raise ValueError("Tipo de saída inválido.")
    tipo_movimentacao = "VENDA_DIRETA" if tipo_saida == "VENDA_DIRETA" else (tipo_legado or "TRANSFERENCIA")
    if tipo_movimentacao not in TIPOS_ROMANEIO:
        raise ValueError("Tipo de romaneio inválido.")
    origem = (form.get("origem") or LOCAL_ESTOQUE_ABATEDOURO).strip()
    destino = DESTINOS_CONTROLADOS[tipo_movimentacao]
    cliente_parceiro_id = form.get("cliente_id") or None
    cliente = None
    cliente_id_legado = None
    if tipo_saida == "VENDA_DIRETA":
        if not cliente_parceiro_id:
            raise ValueError("Venda Direta exige cliente ativo.")
        if not buscar_parceiro(cliente_parceiro_id):
            migrar_clientes_fornecedores_legados(executor="P3.4 lazy compatibility")
        cliente = obter_parceiro_por_papel(cliente_parceiro_id, PAPEL_CLIENTE)
        cliente_id_legado = id_legado_do_parceiro("CLIENTE", cliente["id"])
    elif cliente_parceiro_id:
        raise ValueError("Transferência para LSM não deve possuir cliente.")
    responsavel = (form.get("responsavel") or "").strip()
    observacoes = (form.get("observacoes") or "").strip()
    veiculo = (form.get("veiculo") or "").strip()
    motorista = (form.get("motorista") or "").strip()

    if not data_romaneio:
        raise ValueError("Informe a data do romaneio.")

    if tipo_movimentacao == "HISTORICO_MARCO_ZERO":
        conn_verificacao = conectar()
        cursor_verificacao = conn_verificacao.cursor()
        cursor_verificacao.execute("""
        SELECT COUNT(*) AS total
        FROM expedicoes
        WHERE tipo_movimentacao = 'HISTORICO_MARCO_ZERO'
          AND status <> 'Cancelado'
        """)
        historicos_existentes = int(cursor_verificacao.fetchone()["total"] or 0)
        conn_verificacao.close()
        if historicos_existentes:
            raise ValueError("Já existe um romaneio de transferência histórica do marco zero.")

    numero_romaneio = gerar_numero_romaneio(data_romaneio, tipo_movimentacao)

    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute(q("""
        INSERT INTO expedicoes (
            numero_romaneio,
            data,
            tipo_movimentacao,
            origem,
            destino,
            responsavel,
            observacoes,
            status,
            criado_por,
            perfil_criacao,
            atualizado_em
            ,tipo_saida,cliente_id,cliente_parceiro_id,cliente_snapshot,veiculo,motorista
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """), (
            numero_romaneio,
            data_romaneio,
            tipo_movimentacao,
            origem,
            destino,
            responsavel,
            observacoes,
            "Aberto",
            nome_usuario_atual() or "Sistema",
            perfil_atual() or "sistema",
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            tipo_saida,
            cliente_id_legado,
            cliente["id"] if cliente else None,
            json.dumps(snapshot_parceiro(cliente), ensure_ascii=False, sort_keys=True) if cliente else None,
            veiculo,
            motorista,
        ))
        cursor.execute(q("SELECT id FROM expedicoes WHERE numero_romaneio = ?"), (numero_romaneio,))
        expedicao_id = cursor.fetchone()["id"]
        registrar_evento_romaneio(
            cursor,
            expedicao_id,
            "CRIACAO_ROMANEIO",
            estado_anterior=None,
            estado_novo="Aberto",
            dados_alterados={
                "numero_romaneio": numero_romaneio,
                "data": data_romaneio,
                "tipo_movimentacao": tipo_movimentacao,
                "origem": origem,
                "destino": destino,
                "responsavel": responsavel,
                "observacoes": observacoes,
                "tipo_saida": tipo_saida,
                "cliente_id": cliente_id_legado,
                "cliente_parceiro_id": cliente["id"] if cliente else None,
                "cliente": cliente["razao_social"] if cliente else None,
                "veiculo": veiculo,
                "motorista": motorista,
            },
            idempotency_key=f"CRIACAO-ROMANEIO-{expedicao_id}",
        )

    return numero_romaneio

def buscar_expedicao_por_id(expedicao_id):
    criar_tabelas_expedicao()
    from modules.clientes.services import criar_tabelas_clientes
    from modules.pedidos_venda.services import criar_tabelas_pedidos_venda
    criar_tabelas_clientes()
    criar_tabelas_pedidos_venda()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    SELECT e.*,p.numero AS pedido_venda_numero,c.razao_social AS cliente_nome,c.nome_fantasia AS cliente_fantasia,
        c.documento AS cliente_documento,c.endereco AS cliente_endereco,
        c.complemento AS cliente_complemento,c.bairro AS cliente_bairro,
        c.cidade AS cliente_cidade,c.uf AS cliente_uf,c.status AS cliente_status
    FROM expedicoes e LEFT JOIN clientes c ON c.id=e.cliente_id
    LEFT JOIN pedidos_venda p ON p.id=e.pedido_venda_id
    WHERE e.id = ?
    """), (expedicao_id,))

    expedicao = cursor.fetchone()
    conn.close()
    if not expedicao:
        return None
    expedicao = dict(expedicao)
    if expedicao.get("cliente_snapshot"):
        snapshot = json.loads(expedicao["cliente_snapshot"])
        expedicao.update({
            "cliente_nome": snapshot.get("razao_social"),
            "cliente_fantasia": snapshot.get("nome_fantasia"),
            "cliente_documento": snapshot.get("documento"),
            "cliente_endereco": snapshot.get("endereco"),
            "cliente_complemento": snapshot.get("complemento"),
            "cliente_bairro": snapshot.get("bairro"),
            "cliente_cidade": snapshot.get("cidade"),
            "cliente_uf": snapshot.get("uf"),
        })
    return expedicao


def buscar_itens_expedicao(expedicao_id):
    criar_tabelas_expedicao()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q(f"""
    WITH {cte_movimentacoes_expedicao()}
    SELECT
        i.*,
        cx.codigo_caixa,
        cx.unidade_estoque AS unidade_caixa,
        cx.data_fabricacao,
        cx.data_validade,
        cx.peso_bruto,
        cx.peso_liquido,
        cx.quantidade_bandejas,
        cx.status AS status_caixa,
        cx.disponibilidade AS disponibilidade_caixa,
        cx.origem AS origem_caixa,
        cx.observacoes AS observacoes_caixa,
        COALESCE(le.nome, ?) AS local_atual,
        mov.usuario AS usuario_transferencia,
        mov.criado_em AS data_transferencia
    FROM expedicao_itens i
    LEFT JOIN pa_caixas cx ON cx.id = i.caixa_id
    LEFT JOIN locais_estoque le ON le.id = cx.local_estoque_id
    LEFT JOIN movimentos_expedicao mov ON mov.expedicao_id = i.expedicao_id
        AND mov.caixa_id = i.caixa_id
        AND mov.tipo = ?
    WHERE i.expedicao_id = ? AND COALESCE(i.ativo,1)=1
    ORDER BY i.id ASC
    """), (LOCAL_ESTOQUE_ABATEDOURO, "TRANSFERENCIA", expedicao_id))

    itens = cursor.fetchall()
    conn.close()

    return itens


def buscar_caixas_disponiveis_transferencia():
    from .estoque_service import buscar_estoque_operacional, criar_tabelas_estoque_confiavel

    criar_tabelas_expedicao()
    criar_tabelas_estoque_pi_pa()
    criar_tabelas_estoque_confiavel()

    itens, _ = buscar_estoque_operacional()
    return [
        item for item in itens
        if item["local_estoque"] == LOCAL_ESTOQUE_ABATEDOURO
        and avaliar_elegibilidade_expedicao(
            item, tipo_movimentacao="TRANSFERENCIA"
        )["elegivel"]
    ]


def buscar_historico_caixa_pa(caixa_id):
    criar_tabelas_expedicao()
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q(f"""
    WITH {cte_movimentacoes_expedicao()}
    SELECT
        mov.*,
        origem.nome AS origem_nome,
        destino.nome AS destino_nome,
        e.numero_romaneio
    FROM movimentos_expedicao mov
    LEFT JOIN locais_estoque origem ON origem.id = mov.local_origem_id
    LEFT JOIN locais_estoque destino ON destino.id = mov.local_destino_id
    LEFT JOIN expedicoes e ON e.id = mov.expedicao_id
    WHERE mov.caixa_id = ?
    ORDER BY mov.criado_em ASC, mov.id ASC
    """), (caixa_id,))

    historico = cursor.fetchall()
    conn.close()
    return historico


def buscar_movimentacoes_pa(limite=80):
    criar_tabelas_expedicao()
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q(f"""
    WITH {cte_movimentacoes_expedicao()}
    SELECT
        mov.*,
        cx.codigo_caixa,
        cx.sku,
        MIN(comp.op_id) AS op_id,
        origem.nome AS origem_nome,
        destino.nome AS destino_nome,
        e.numero_romaneio
    FROM movimentos_expedicao mov
    INNER JOIN pa_caixas cx ON cx.id = mov.caixa_id
    LEFT JOIN pa_caixa_composicao comp ON comp.caixa_id = cx.id
    LEFT JOIN locais_estoque origem ON origem.id = mov.local_origem_id
    LEFT JOIN locais_estoque destino ON destino.id = mov.local_destino_id
    LEFT JOIN expedicoes e ON e.id = mov.expedicao_id
    GROUP BY
        mov.id,
        mov.caixa_id,
        mov.local_origem_id,
        mov.local_destino_id,
        mov.tipo,
        mov.expedicao_id,
        mov.usuario,
        mov.criado_em,
        mov.fonte,
        cx.codigo_caixa,
        cx.sku,
        origem.nome,
        destino.nome,
        e.numero_romaneio
    ORDER BY mov.criado_em DESC, mov.id DESC
    LIMIT ?
    """), (limite,))

    movimentacoes = cursor.fetchall()
    conn.close()
    return movimentacoes


def montar_contexto_estoque_produtos():
    """
    Monta a tela de estoque PI/PA com uma unica conexao de leitura.

    As funcoes publicas continuam existindo para as demais telas, mas a rota
    /estoque-produtos evita pagar o custo de varias conexoes curtas ao banco.
    """
    criar_tabelas_expedicao()
    criar_tabelas_estoque_pi_pa()

    conn = conectar()
    cursor = conn.cursor()

    try:
        cursor.execute(q("""
        SELECT
            pi.op_id,
            op.data AS data_op,
            pi.sku,
            COALESCE(SUM(
                CASE
                    WHEN pi.tipo LIKE 'ENTRADA%' THEN pi.quantidade_bandejas
                    WHEN pi.tipo LIKE 'SAIDA%' THEN -pi.quantidade_bandejas
                    ELSE pi.quantidade_bandejas
                END
            ), 0) AS saldo_bandejas
        FROM estoque_produto_intermediario pi
        LEFT JOIN ordens_producao op ON op.id = pi.op_id
        GROUP BY pi.op_id, op.data, pi.sku
        HAVING COALESCE(SUM(
                CASE
                    WHEN pi.tipo LIKE 'ENTRADA%' THEN pi.quantidade_bandejas
                    WHEN pi.tipo LIKE 'SAIDA%' THEN -pi.quantidade_bandejas
                    ELSE pi.quantidade_bandejas
                END
            ), 0) <> 0
        ORDER BY op.data ASC, pi.op_id ASC
        """))
        saldos_pi = cursor.fetchall()

        cursor.execute(q("""
        SELECT *
        FROM estoque_produto_intermediario
        ORDER BY data_movimentacao DESC, id DESC
        LIMIT ?
        """), (50,))
        movimentacoes_pi = cursor.fetchall()

        cursor.execute(q(f"""
        WITH {cte_movimentacoes_expedicao()}
        SELECT
            mov.*,
            cx.codigo_caixa,
            cx.unidade_estoque,
            cx.sku,
            MIN(comp.op_id) AS op_id,
            origem.nome AS origem_nome,
            destino.nome AS destino_nome,
            e.numero_romaneio
        FROM movimentos_expedicao mov
        INNER JOIN pa_caixas cx ON cx.id = mov.caixa_id
        LEFT JOIN pa_caixa_composicao comp ON comp.caixa_id = cx.id
        LEFT JOIN locais_estoque origem ON origem.id = mov.local_origem_id
        LEFT JOIN locais_estoque destino ON destino.id = mov.local_destino_id
        LEFT JOIN expedicoes e ON e.id = mov.expedicao_id
        GROUP BY
            mov.id,
            mov.caixa_id,
            mov.local_origem_id,
            mov.local_destino_id,
            mov.tipo,
            mov.expedicao_id,
            mov.usuario,
            mov.criado_em,
            mov.fonte,
            cx.codigo_caixa,
            cx.unidade_estoque,
            cx.sku,
            origem.nome,
            destino.nome,
            e.numero_romaneio
        ORDER BY mov.criado_em DESC, mov.id DESC
        LIMIT ?
        """), (80,))
        movimentacoes_pa = cursor.fetchall()

        cursor.execute(q("""
        SELECT
            cx.*,
            COALESCE(le.nome, ?) AS local_estoque
        FROM pa_caixas cx
        LEFT JOIN locais_estoque le ON le.id = cx.local_estoque_id
        ORDER BY cx.id DESC
        LIMIT ?
        """), (LOCAL_ESTOQUE_ABATEDOURO, 80))
        caixas_pa = cursor.fetchall()

        cursor.execute(q("""
        SELECT
            COALESCE(le.nome, ?) AS local_estoque,
            cx.sku,
            cx.condicao,
            cx.disponibilidade,
            COALESCE(COUNT(CASE WHEN cx.status = ? THEN 1 END), 0) AS quantidade_caixas,
            COALESCE(SUM(CASE WHEN cx.status = ? THEN cx.peso_liquido ELSE 0 END), 0) AS peso_liquido_total,
            COALESCE(SUM(CASE WHEN cx.status = ? THEN cx.peso_bruto ELSE 0 END), 0) AS peso_bruto_total
        FROM pa_caixas cx
        LEFT JOIN locais_estoque le ON le.id = cx.local_estoque_id
        WHERE COALESCE(cx.estoque_operacional, 0) = 1
        GROUP BY COALESCE(le.nome, ?), cx.sku, cx.condicao, cx.disponibilidade
        ORDER BY local_estoque ASC, cx.sku ASC
        """), (
            LOCAL_ESTOQUE_ABATEDOURO,
            "Em estoque",
            "Em estoque",
            "Em estoque",
            LOCAL_ESTOQUE_ABATEDOURO,
        ))
        saldo_pa_por_local = cursor.fetchall()

        cursor.execute(q("""
        SELECT
            COALESCE(COUNT(CASE WHEN status = ? AND condicao='CONFORME' AND disponibilidade='DISPONIVEL' THEN 1 END), 0) AS saldo_pa_caixas,
            COALESCE(SUM(CASE WHEN status = ? AND condicao='CONFORME' AND disponibilidade='DISPONIVEL' THEN quantidade_bandejas ELSE 0 END), 0) AS saldo_pa_bandejas,
            COALESCE(SUM(CASE WHEN status = ? AND condicao='CONFORME' AND disponibilidade='DISPONIVEL' THEN peso_liquido ELSE 0 END), 0) AS saldo_pa_kg,
            COALESCE(COUNT(CASE WHEN condicao='NAO_CONFORME' AND disponibilidade IN ('BLOQUEADO','REPROCESSAMENTO') THEN 1 END), 0) AS pa_bloqueado_caixas,
            COALESCE(SUM(CASE WHEN condicao='NAO_CONFORME' AND disponibilidade IN ('BLOQUEADO','REPROCESSAMENTO') THEN peso_liquido ELSE 0 END), 0) AS pa_bloqueado_kg
        FROM pa_caixas
        WHERE COALESCE(estoque_operacional, 0) = 1
        """), ("Em estoque", "Em estoque", "Em estoque"))
        resumo_pa = cursor.fetchone()
    finally:
        conn.close()

    resumo = {
        "saldo_pi_bandejas": sum(float(item["saldo_bandejas"] or 0) for item in saldos_pi),
        "ops_com_pi": len({item["op_id"] for item in saldos_pi}),
        "saldo_pa_caixas": int(resumo_pa["saldo_pa_caixas"] or 0),
        "saldo_pa_bandejas": float(resumo_pa["saldo_pa_bandejas"] or 0),
        "saldo_pa_kg": float(resumo_pa["saldo_pa_kg"] or 0),
        "pa_bloqueado_caixas": int(resumo_pa["pa_bloqueado_caixas"] or 0),
        "pa_bloqueado_kg": float(resumo_pa["pa_bloqueado_kg"] or 0),
    }

    return {
        "saldos_pi": saldos_pi,
        "movimentacoes_pi": movimentacoes_pi,
        "movimentacoes_pa": movimentacoes_pa,
        "caixas_pa": caixas_pa,
        "saldo_pa_por_local": saldo_pa_por_local,
        "resumo": resumo,
    }


def confirmar_transferencia_romaneio(expedicao_id, caixa_ids):
    """Fluxo legado desativado; o fluxo oficial é estoque_service.concluir_romaneio."""
    raise RuntimeError(
        "Fluxo legado desativado. Use reservar_itens() e concluir_romaneio(), "
        "que registram a movimentação em estoque_eventos."
    )

    # Mantido temporariamente abaixo apenas como referência histórica para remoção futura.
    criar_tabelas_expedicao()
    criar_tabelas_estoque_pi_pa()

    ids = []
    for caixa_id in caixa_ids:
        try:
            caixa_id_int = int(caixa_id)
        except (TypeError, ValueError):
            raise ValueError("Caixa invalida selecionada.")
        ids.append(caixa_id_int)

    if not ids:
        raise ValueError("Selecione ao menos uma caixa para transferir.")

    if len(ids) != len(set(ids)):
        raise ValueError("A mesma caixa nao pode ser transferida duas vezes no romaneio.")

    usuario = nome_usuario_atual() or "Sistema"
    agora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    conn = conectar()
    cursor = conn.cursor()

    try:
        expedicao = buscar_expedicao_por_id(expedicao_id)
        if not expedicao:
            raise ValueError("Romaneio nao encontrado.")
        if expedicao["status"] != "Aberto":
            raise ValueError("Somente romaneios abertos podem ser confirmados.")
        if expedicao["tipo_movimentacao"] != "TRANSFERENCIA":
            raise ValueError("Este romaneio nao e de transferencia.")
        if not destino_transferencia_valido(expedicao["destino"]):
            raise ValueError("Nesta sprint o destino permitido e Camara Fria LSM.")

        origem_id = obter_local_estoque_id_cursor(cursor, LOCAL_ESTOQUE_ABATEDOURO)
        destino_id = obter_local_estoque_id_cursor(cursor, LOCAL_ESTOQUE_LSM)

        caixas = []
        for caixa_id in ids:
            cursor.execute(q("""
            SELECT cx.*, comp.op_id
            FROM pa_caixas cx
            LEFT JOIN pa_caixa_composicao comp ON comp.caixa_id = cx.id
            WHERE cx.id = ?
            LIMIT 1
            """), (caixa_id,))
            caixa = cursor.fetchone()

            if not caixa:
                raise ValueError(f"Caixa inexistente: {caixa_id}.")
            if caixa["status"] != "Em estoque":
                raise ValueError(f"Caixa {caixa['codigo_caixa']} nao esta disponivel para transferencia.")
            if int(caixa["local_estoque_id"] or 0) != int(origem_id):
                raise ValueError(f"Caixa {caixa['codigo_caixa']} nao esta no Abatedouro.")

            caixas.append(caixa)

        for caixa in caixas:
            cursor.execute(q("""
            UPDATE pa_caixas
            SET local_estoque_id = ?
            WHERE id = ?
              AND local_estoque_id = ?
              AND status = ?
            """), (destino_id, caixa["id"], origem_id, "Em estoque"))

            if cursor.rowcount != 1:
                raise ValueError(f"Caixa {caixa['codigo_caixa']} nao pode ser transferida.")

            cursor.execute(q("""
            INSERT INTO expedicao_itens (
                expedicao_id,
                caixa_id,
                op_id,
                sku,
                quantidade_unidades,
                quantidade_kg
            ) VALUES (?, ?, ?, ?, ?, ?)
            """), (
                expedicao_id,
                caixa["id"],
                caixa["op_id"],
                caixa["sku"],
                1,
                float(caixa["peso_liquido"] or 0),
            ))

            cursor.execute(q("""
            INSERT INTO pa_movimentacoes (
                caixa_id,
                local_origem_id,
                local_destino_id,
                tipo,
                expedicao_id,
                usuario,
                criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """), (
                caixa["id"],
                origem_id,
                destino_id,
                "TRANSFERENCIA",
                expedicao_id,
                usuario,
                agora,
            ))

        cursor.execute(q("""
        UPDATE expedicoes
        SET status = ?,
            responsavel = COALESCE(NULLIF(responsavel, ''), ?)
        WHERE id = ?
        """), ("Concluído", usuario, expedicao_id))

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "caixas": len(caixas),
        "peso_liquido": round(sum(float(caixa["peso_liquido"] or 0) for caixa in caixas), 3),
        "peso_bruto": round(sum(float(caixa["peso_bruto"] or 0) for caixa in caixas), 3),
    }


def calcular_resumo_itens_expedicao(itens):
    total_itens = len(itens)
    total_unidades = sum(float(item["quantidade_unidades"] or 0) for item in itens)
    total_kg = sum(float(item["quantidade_kg"] or 0) for item in itens)
    total_pacotes = sum(float(item["quantidade_pacotes"] or 0) for item in itens)
    total_galinhas = sum(float(item["quantidade_galinhas"] or 0) for item in itens)
    total_caixas = sum(
        1 if item["caixa_id"] else float(item["quantidade_unidades"] or 0)
        for item in itens
        if (item["unidade_estoque"] or "CAIXA") == "CAIXA"
    )
    total_bandejas = sum(
        float(item["quantidade_bandejas"] or item["quantidade_unidades"] or 0)
        for item in itens
        if (item["unidade_estoque"] or "CAIXA") == "CAIXA"
    )
    total_peso_bruto = sum(float(item["peso_bruto"] or 0) for item in itens)
    total_tara = sum(float(item["peso_tara"] or 0) for item in itens)

    return {
        "total_itens": total_itens,
        "total_unidades": round(total_unidades, 2),
        "total_kg": round(total_kg, 3),
        "total_pacotes": int(total_pacotes),
        "total_galinhas": int(total_galinhas),
        "total_caixas": total_caixas,
        "total_bandejas": round(total_bandejas, 2),
        "total_peso_bruto": round(total_peso_bruto, 3),
        "total_tara": round(total_tara, 3),
    }


def calcular_resumo_mz(itens):
    """Consolida somente os valores efetivamente salvos no documento histórico."""
    pacotes_v1 = sum(
        int(item["quantidade_pacotes"] or 0)
        for item in itens
        if item["sku"] == "Galinha Inteira" and int(item["galinhas_por_pacote"] or 0) == 1
    )
    pacotes_v2 = sum(
        int(item["quantidade_pacotes"] or 0)
        for item in itens
        if item["sku"] == "Galinha Inteira" and int(item["galinhas_por_pacote"] or 0) == 2
    )
    caixas_cortada = sum(
        int(item["quantidade_unidades"] or 0)
        for item in itens
        if item["sku"] == "Galinha Cortada"
    )
    peso_cortada = round(sum(
        float(item["quantidade_kg"] or 0)
        for item in itens
        if item["sku"] == "Galinha Cortada"
    ), 3)
    return {
        "pacotes_v1": pacotes_v1,
        "pacotes_v2": pacotes_v2,
        "total_pacotes": pacotes_v1 + pacotes_v2,
        "total_galinhas": pacotes_v1 + (pacotes_v2 * 2),
        "caixas_cortada": caixas_cortada,
        "peso_cortada": peso_cortada,
        "tem_totais": bool(itens),
        "valido": bool(itens)
        and (pacotes_v1 > 0 or pacotes_v2 > 0 or caixas_cortada > 0)
        and ((caixas_cortada > 0 and peso_cortada > 0) or (caixas_cortada == 0 and peso_cortada == 0)),
    }


def salvar_item_expedicao(expedicao_id, form):
    """
    Salva item manual do romaneio.

    Sprint 1.2:
    - Itens manuais.
    - Sem baixa de estoque.
    - Sem vínculo obrigatório com OP.
    - Sem impacto na DRE, Financeiro ou Almoxarifado.
    """
    criar_tabelas_expedicao()

    expedicao = buscar_expedicao_por_id(expedicao_id)

    if not expedicao:
        raise ValueError("Romaneio não encontrado.")

    if expedicao["status"] != "Aberto":
        raise ValueError("Só é possível adicionar itens em romaneios abertos.")

    sku = (form.get("sku") or "").strip()
    quantidade_unidades = float(form.get("quantidade_unidades") or 0)
    quantidade_kg = float(form.get("quantidade_kg") or 0)

    if sku not in ["Galinha Cortada", "Galinha Inteira"]:
        raise ValueError("Selecione um SKU válido.")

    if quantidade_unidades < 0 or quantidade_kg < 0:
        raise ValueError("As quantidades não podem ser negativas.")

    if quantidade_unidades <= 0 and quantidade_kg <= 0:
        raise ValueError("Informe pelo menos uma quantidade para o item.")

    conn = conectar()
    cursor = conn.cursor()

    cursor.execute(q("""
    INSERT INTO expedicao_itens (
        expedicao_id,
        op_id,
        sku,
        quantidade_unidades,
        quantidade_kg
    ) VALUES (?, ?, ?, ?, ?)
    """), (
        expedicao_id,
        None,
        sku,
        quantidade_unidades,
        quantidade_kg
    ))

    conn.commit()
    conn.close()
