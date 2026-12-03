"""Identidade logística, sem escrita nas fontes de saldo de PI ou PA."""

from contextlib import contextmanager
from datetime import date
from pathlib import Path
import re
from uuid import uuid4

from database import DATABASE_URL, q, transaction
from modules.label_printing.pdf_caixa import consultar_caixa_codigo, id_identificador_caixa
from modules.label_printing.services import buscar_caixa_etiqueta_cursor, caixa_etiqueta_inativa


def migrar_identidade_logistica():
    """Aplica o mesmo DDL aditivo no PostgreSQL e no SQLite."""
    arquivo = Path(__file__).resolve().parents[2] / "database" / "20261203_identidade_logistica.sql"
    with _escrita() as cursor:
        if DATABASE_URL:
            cursor.execute("SELECT pg_advisory_xact_lock(20261203, 1)")
        for comando in arquivo.read_text(encoding="utf-8-sig").split(";"):
            if comando.strip():
                cursor.execute(comando)


@contextmanager
def _escrita():
    with transaction() as conn:
        cursor = conn.cursor()
        if not DATABASE_URL:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("BEGIN IMMEDIATE")
        yield cursor


def _texto(valor, campo):
    if not isinstance(valor, str) or not valor.strip():
        raise ValueError(f"Informe {campo}.")
    return valor.strip()


def _evento(cursor, tipo, autor, *, unidade=None, caixa_id=None, motivo=None):
    cursor.execute(q("""
        INSERT INTO unidade_logistica_eventos
            (id, unidade_id, caixa_legada_id, tipo, versao, motivo, autor)
        VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING
    """), (str(uuid4()), unidade["id"] if unidade else None, caixa_id, tipo,
           unidade["versao"] if unidade else None, motivo, autor))
    if unidade and cursor.rowcount != 1:
        raise RuntimeError("Evento logístico já registrado para a versão.")


def _unidade(cursor, id_unidade, *, bloquear=False):
    sql = "SELECT * FROM unidades_logisticas WHERE id=?"
    if bloquear and DATABASE_URL:
        sql += " FOR UPDATE"
    cursor.execute(q(sql), (id_unidade,))
    linha = cursor.fetchone()
    if linha is None:
        raise LookupError("Unidade logística não encontrada.")
    return dict(linha)


def _inserir(cursor, tipo, natureza, autor, *, recipiente_id=None, caixa_id=None):
    identificador = uuid4()
    codigo = f"UL-{identificador.hex.upper()}"
    cursor.execute(q("SELECT 1 FROM pa_caixas WHERE UPPER(codigo_caixa)=?"), (codigo,))
    if cursor.fetchone():
        raise ValueError("Código logístico em conflito com o legado.")
    cursor.execute(q("""
        INSERT INTO unidades_logisticas
            (id, codigo, tipo, natureza, recipiente_id, caixa_legada_id, estado, criado_por)
        VALUES (?, ?, ?, ?, ?, ?, 'ATIVA', ?)
    """), (str(identificador), codigo, tipo, natureza, recipiente_id, caixa_id, autor))
    unidade = _unidade(cursor, str(identificador))
    _evento(cursor, "ASSOCIADA" if caixa_id else "CRIADA", autor, unidade=unidade, caixa_id=caixa_id)
    return unidade


def criar_unidade(tipo, natureza, autor, *, recipiente_id=None):
    tipo = _texto(tipo, "o tipo da unidade")
    autor = _texto(autor, "o responsável")
    if natureza not in {"RECIPIENTE", "CICLO"} or (recipiente_id and natureza != "CICLO"):
        raise ValueError("Natureza ou recipiente incompatível.")
    with _escrita() as cursor:
        if recipiente_id:
            recipiente = _unidade(cursor, recipiente_id, bloquear=True)
            if recipiente["natureza"] != "RECIPIENTE" or recipiente["estado"] != "ATIVA":
                raise ValueError("O recipiente deve estar ativo.")
            cursor.execute(q("""
                SELECT 1 FROM unidades_logisticas
                WHERE recipiente_id=? AND estado='ATIVA'
            """), (recipiente_id,))
            if cursor.fetchone():
                raise ValueError("O recipiente já tem um ciclo ativo.")
        return _inserir(cursor, tipo, natureza, autor, recipiente_id=recipiente_id)


def encerrar_unidade(id_unidade, versao, autor, motivo):
    autor = _texto(autor, "o responsável")
    motivo = _texto(motivo, "o motivo")
    with _escrita() as cursor:
        unidade = _unidade(cursor, id_unidade, bloquear=True)
        if unidade["versao"] != versao or unidade["estado"] != "ATIVA":
            raise ValueError("O estado ou a versão da unidade mudou.")
        cursor.execute(q("""
            SELECT 1 FROM unidades_logisticas WHERE recipiente_id=? AND estado='ATIVA'
        """), (id_unidade,))
        if cursor.fetchone():
            raise ValueError("Encerre o ciclo ativo antes de encerrar o recipiente.")
        cursor.execute(q("UPDATE unidades_logisticas SET estado='ENCERRADA', versao=versao+1 WHERE id=?"),
                       (id_unidade,))
        unidade = _unidade(cursor, id_unidade)
        _evento(cursor, "ENCERRADA", autor, unidade=unidade, caixa_id=unidade["caixa_legada_id"], motivo=motivo)
        return unidade


def _classificar(cursor, caixa, ops):
    if (caixa["unidade_estoque"] or "").strip().upper() == "PACOTE":
        return "POSICAO_PACOTE"
    if caixa_etiqueta_inativa(caixa, ops):
        return "LEGADO_INATIVO"
    if (caixa["unidade_estoque"] or "").strip().upper() != "CAIXA":
        return "NATUREZA_NAO_COMPROVADA"
    if not caixa["codigo_caixa"] or not caixa["sku"] or not ops or any(not op["status"] for op in ops):
        return "HISTORICO_INCOMPLETO"
    if (caixa["origem"] or "").strip().casefold() not in {"embalagem secundária", "embalagem secundaria"}:
        return "ORIGEM_FISICA_NAO_COMPROVADA"
    codigo = caixa["codigo_caixa"].upper()
    candidato = id_identificador_caixa(codigo)
    cursor.execute(q("""
        SELECT 1 FROM pa_caixas WHERE id<>? AND (UPPER(codigo_caixa)=? OR id=?)
    """), (caixa["id"], codigo, candidato))
    if cursor.fetchone():
        return "CODIGO_AMBIGUO"
    try:
        date.fromisoformat(str(caixa["data_fabricacao"]))
    except ValueError:
        return "HISTORICO_INCOMPLETO"
    return "CAIXA_FISICA_CANDIDATA"


def diagnosticar_caixa_legada(caixa_id):
    with transaction() as conn:
        cursor = conn.cursor()
        caixa, ops = buscar_caixa_etiqueta_cursor(cursor, caixa_id)
        return _classificar(cursor, caixa, ops)


def associar_caixa_legada(caixa_id, autor):
    """Registra uma associação explícita ou preserva a pendência de classificação."""
    autor = _texto(autor, "o responsável")
    with _escrita() as cursor:
        caixa, ops = buscar_caixa_etiqueta_cursor(cursor, caixa_id, bloquear=True)
        cursor.execute(q("SELECT * FROM unidades_logisticas WHERE caixa_legada_id=?"), (caixa_id,))
        existente = cursor.fetchone()
        if existente:
            return {"unidade": dict(existente), "classificacao": _classificar(cursor, caixa, ops)}
        classificacao = _classificar(cursor, caixa, ops)
        if classificacao != "CAIXA_FISICA_CANDIDATA":
            _evento(cursor, "ASSOCIACAO_PENDENTE", autor, caixa_id=caixa_id, motivo=classificacao)
            return {"unidade": None, "classificacao": classificacao}
        unidade = _inserir(cursor, "CAIXA", "CICLO", autor, caixa_id=caixa_id)
        return {"unidade": unidade, "classificacao": classificacao}


def eh_codigo_logistico(codigo):
    return re.fullmatch(r"UL-[0-9A-F]{32}", codigo) is not None


def resolver_identidade(codigo):
    """Mantém a resolução de etiquetas antigas e consulta a identidade genérica por namespace."""
    if id_identificador_caixa(codigo) is not None:
        return consultar_caixa_codigo(codigo)
    if not eh_codigo_logistico(codigo):
        raise LookupError("Identificador de caixa inválido.")
    with transaction() as conn:
        cursor = conn.cursor()
        cursor.execute(q("""
            SELECT 1 FROM pa_caixas WHERE UPPER(codigo_caixa)=?
        """), (codigo,))
        if cursor.fetchone():
            raise LookupError("Identificador em conflito com o legado.")
        cursor.execute(q("SELECT * FROM unidades_logisticas WHERE codigo=?"), (codigo,))
        linha = cursor.fetchone()
        if linha is None:
            raise LookupError("Unidade logística não encontrada.")
        unidade = dict(linha)
        inativa = unidade["estado"] != "ATIVA"
        if unidade["caixa_legada_id"] is not None:
            caixa, ops = buscar_caixa_etiqueta_cursor(cursor, unidade["caixa_legada_id"])
            inativa = inativa or caixa_etiqueta_inativa(caixa, ops)
        return {**unidade, "inativa": inativa}
