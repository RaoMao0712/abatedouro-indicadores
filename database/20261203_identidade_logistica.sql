CREATE TABLE IF NOT EXISTS unidades_logisticas (
    id TEXT PRIMARY KEY,
    codigo TEXT NOT NULL UNIQUE CHECK (codigo LIKE 'UL-%'),
    tipo TEXT NOT NULL CHECK (length(trim(tipo)) > 0),
    natureza TEXT NOT NULL CHECK (natureza IN ('RECIPIENTE', 'CICLO')),
    recipiente_id TEXT REFERENCES unidades_logisticas(id) ON DELETE RESTRICT,
    caixa_legada_id INTEGER UNIQUE REFERENCES pa_caixas(id) ON DELETE RESTRICT,
    estado TEXT NOT NULL CHECK (estado IN ('ATIVA', 'ENCERRADA')),
    versao INTEGER NOT NULL DEFAULT 1 CHECK (versao >= 1),
    criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    criado_por TEXT NOT NULL CHECK (length(trim(criado_por)) > 0),
    CHECK (recipiente_id IS NULL OR natureza = 'CICLO'),
    CHECK (caixa_legada_id IS NULL OR natureza = 'CICLO')
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_unidade_logistica_ciclo_ativo
    ON unidades_logisticas(recipiente_id)
    WHERE recipiente_id IS NOT NULL AND estado = 'ATIVA';

CREATE TABLE IF NOT EXISTS unidade_logistica_eventos (
    id TEXT PRIMARY KEY,
    unidade_id TEXT REFERENCES unidades_logisticas(id) ON DELETE RESTRICT,
    caixa_legada_id INTEGER REFERENCES pa_caixas(id) ON DELETE RESTRICT,
    tipo TEXT NOT NULL CHECK (tipo IN ('CRIADA', 'ASSOCIADA', 'ENCERRADA', 'ASSOCIACAO_PENDENTE')),
    versao INTEGER,
    motivo TEXT,
    autor TEXT NOT NULL CHECK (length(trim(autor)) > 0),
    criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((tipo = 'ASSOCIACAO_PENDENTE' AND unidade_id IS NULL
            AND caixa_legada_id IS NOT NULL AND versao IS NULL AND motivo IS NOT NULL)
        OR (tipo <> 'ASSOCIACAO_PENDENTE' AND unidade_id IS NOT NULL AND versao IS NOT NULL AND versao > 0)),
    UNIQUE (unidade_id, versao)
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_unidade_logistica_pendencia
    ON unidade_logistica_eventos(caixa_legada_id, motivo)
    WHERE tipo = 'ASSOCIACAO_PENDENTE';
