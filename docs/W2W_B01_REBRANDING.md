# W2W-B01 — Rebranding e consolidação da identidade visual

## Referência

- Transição comercial: FrigoDatta → Wings2Win (W2W).
- Base anterior: `1adebec36c0379ac7563b150595f0c5ea8515572`.
- Branch: `w2w-b01-rebranding`.
- Produção: `main`, serviço `abatedouro-indicadores`.
- Guia: [Identidade visual do Wings2Win](IDENTIDADE_VISUAL_WINGS2WIN.md).

## Entrega

A marca foi aplicada no login, cabeçalho compartilhado, títulos e metadados, favicons, contexto de navegação, identificação em impressos e relatórios, etiqueta ZPL e exportação DRE. Os ativos vetoriais foram traçados a partir da arte aprovada e mantêm o conjunto W2W, numeral, barras e seta. As versões horizontal, compacta, monocromática e para fundo escuro usam os mesmos contornos.

A identidade de São Pedro permanece em seu ativo original. O nome comercial e a assinatura tecnológica ficam separados dos dados do emitente legal e dos identificadores de integração. O escopo preserva regras operacionais, autenticação, dados, configurações, URL e infraestrutura.

## Validação e reversão

A validação compara a suíte da mudança com a revisão-base e verifica renderização, carregamento dos ativos, autenticação, perfis existentes e saídas de documentos. O deploy deve publicar exatamente a revisão integrada em `main`. O deploy da revisão-base é o ponto de restauração da versão, pois a intervenção não introduz migrations nem alterações de esquema.

## Evidências de homologação

Foram capturados pares de imagens da revisão-base e da alteração com dados de teste. A pasta local `w2w-b01-evidencias` contém login, Início, cabeçalho, dashboard, Consultar OP, Qualidade, vistas móveis, a conferência analítica em PDF e a planilha DRE. O catálogo de ativos foi verificado por HTTP local. O relatório PDF foi aberto, renderizado e inspecionado. O teste de regressão de reprocessamento em PostgreSQL confirmou o percurso até o ciclo 2.

A validação não requer alterar o banco de produção nem reemitir documentos históricos.

Na execução comparativa da suíte completa, a revisão-base teve 1.137 aprovações, 224 ignorados, 19 falhas e 192 erros de teste. A execução do rebranding reproduziu os mesmos 19 casos de falha e 192 erros e sinalizou dois contratos visuais com versões antigas de CSS. As expectativas visuais foram atualizadas e o reteste do arquivo de navegação teve 29 aprovações. O teste direcionado de PostgreSQL e os dois testes de PDF e conferência também passaram.

## Atualização W2W-B01.1

A referência visual definitiva substitui os ativos deste marco. O [guia de identidade visual](IDENTIDADE_VISUAL_WINGS2WIN.md) registra a arte vigente, seus derivados e as aplicações no ERP. As evidências e os resultados acima documentam a entrega original.
