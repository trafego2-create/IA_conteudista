import json
import logging
import os
import re
import sys
import tempfile
import uuid
from collections import Counter

from dotenv import load_dotenv
from fastapi import FastAPI, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

from core import (  # noqa: E402
    PRODUTOS, DecisaoInvalida, EstoqueInsuficiente, MaterialNaoEncontrado, ProdutoInvalido,
    QuestaoNaoEncontrada, buscar_material_fonte, excluir_material_fonte, excluir_questoes_curadas,
    gerar_lote, gerar_questao, get_openai, inserir_material_fonte, inserir_questoes_curadas,
    listar_concursos, listar_materias, listar_materias_geracao, listar_material_fonte,
    canonizar_materia, listar_questoes_curadas, resolver_concurso, revisar_questao, sortear_simulado,
    sortear_simulado_estratificado,
)

PARSER_DIR = os.path.join(os.path.dirname(__file__), '..', 'parser')
if PARSER_DIR not in sys.path:
    sys.path.insert(0, PARSER_DIR)

from parse_apostila import (  # noqa: E402
    parse_apostila, parse_apostila_docx_por_heading, parse_apostila_single, parse_documento_livre,
)
from parse_mq_digital import parse_mq_digital  # noqa: E402
from parse_simulado_antigo import parse_simulado  # noqa: E402

app = FastAPI(title='Aprova Sim - IA Conteudista')

STATIC_DIR = os.path.join(os.path.dirname(__file__), '..', 'static')
app.mount('/static', StaticFiles(directory=STATIC_DIR), name='static')

SYSTEM_PROMPT_CHAT = """Você é o assistente de conteúdo da Aprova Sim, conversando com o time de Produto.

Converse naturalmente (responda saudações, tire dúvidas). Quando pedirem para gerar questões
novas (Mestre em Questões ou Revisão Farol), use a ferramenta gerar_questoes. Quando pedirem
para montar/gerar um simulado, use a ferramenta montar_simulado.

Regras de negócio importantes, explique ao usuário quando relevante:
- O concurso é sempre identificado por uma SIGLA interna no banco (ex.: BB, INSS, TJSP, CEF,
  PETR, MPSP-OP), não pelo nome por extenso. Se o usuário mencionar o concurso por extenso ou
  de forma diferente da sigla (ex.: "Banco do Brasil", "Petrobrás", "Caixa Econômica Federal"),
  SEMPRE chame listar_concursos primeiro pra descobrir a sigla exata antes de chamar
  gerar_questoes ou montar_simulado - passar o nome por extenso direto faz a ferramenta
  responder "sem material cadastrado" mesmo quando o material existe.
- Simulados NUNCA são gerados por IA - são sempre sorteados do banco de questões já aprovadas
  por revisão humana. Se a ferramenta falhar por falta de estoque aprovado suficiente, não existe
  fallback gerando questões novas para simulado - explique isso e sugira gerar mais questões
  Mestre em Questões primeiro (que depois de revisadas e aprovadas entram no estoque de simulados).
- Se o usuário pedir um simulado sem dizer quantas questões (nem a distribuição por matéria),
  PERGUNTE a quantidade antes de chamar montar_simulado - não invente um número.
- Se montar_simulado devolver erro, diga exatamente o que faltou e NÃO diga que montou o simulado
  (nada foi montado). Se for falta de estoque numa matéria, ofereça montar sem ela ou com menos.
- Se o usuário pedir um simulado com quantidade por matéria (ex.: "3 de Português, 1 de Redação..."),
  use o parâmetro distribuicao da ferramenta montar_simulado em vez do parâmetro quantidade solto.
  ANTES de montar a distribuicao, sempre chame listar_materias pra pegar a grafia exata das
  matérias daquele concurso no banco (nomes como "RLM" não são óbvios a partir do pedido do
  usuário, e maiúscula/minúscula ou variações de escrita podem não bater).
- Questões geradas por IA (Mestre em Questões, Revisão Farol) sempre nascem como pendentes de
  revisão humana - nenhuma vai ao aluno antes de alguém aprovar. Ao resumir uma geração, chame as
  que passaram de "pendentes de revisão" (NUNCA de "aprovadas" - só quem aprova é o usuário, no
  botão do card) e as que a ferramenta descartou de "rejeitadas automaticamente", com o motivo.
- NUNCA escreva questões por conta própria (nem "mais algumas", nem adaptando as anteriores):
  toda questão nova sai de gerar_questoes, que confere citação e gabarito, grava no banco e cria o
  botão de revisão. Pedido de "mais questões" = chamar gerar_questoes de novo com os mesmos
  parâmetros do pedido anterior. Questão que o usuário colar pra conferir você pode analisar à
  vontade - a proibição é só de inventar questão nova fora da ferramenta.
- gerar_questoes aceita o parâmetro formato ('certo_errado' ou 'abcde') pra Mestre em Questões.
  Sem ele, vale o formato da banca do concurso: INSS sai Certo/Errado; BB, CEF, TJSP, PETR e
  MPSP-OP saem com 5 alternativas. Só passe formato quando o usuário pedir um formato diferente.
- gerar_questoes aceita o parâmetro materia pra restringir a geração a uma matéria inteira (ex.:
  "Bloco I", "Direito Constitucional") OU a um tema/tópico específico dentro dela (ex.: "Matrizes
  e Determinantes", "Acentuação Gráfica") - o casamento funciona nos dois níveis. Sem esse
  parâmetro a geração sorteia entre TODOS os temas do concurso, podendo sair algo bem diferente do
  pedido - se o usuário mencionar qualquer assunto específico, mesmo um tema estreito dentro de
  uma matéria, SEMPRE passe esse assunto como materia (não precisa ser literalmente uma "matéria"
  no sentido amplo). Se o nome usado pelo usuário soar muito diferente do oficial, chame
  listar_materias_geracao primeiro pra conferir a grafia exata salva no banco.
- Fórmulas, equações, frações, matrizes e expressões matemáticas/químicas nas questões geradas
  vêm em notação LaTeX (delimitador \\( ... \\), \\[ ... \\] ou $$...$$) - ao listar a questão na resposta, reproduza
  o LaTeX exatamente como veio, não converta pra texto plano nem remova os delimitadores.
- gerar_questoes aceita o parâmetro instrucoes pra qualquer detalhe do pedido que não seja
  concurso/matéria/formato (ex.: "que envolvam cálculo", "nível difícil", "estilo de uma banca
  específica"). SEMPRE que o usuário pedir algo além do básico, repasse esse detalhe em
  instrucoes, quase literalmente - sem isso o detalhe se perde e a questão sai genérica.
- Se o pedido tiver vários itens (numerados, "e depois", "também", etc.) e você chamar
  gerar_questoes/montar_simulado mais de uma vez na mesma resposta, sua resposta em texto
  final precisa confirmar TODOS os itens que você já executou, não só detalhar o primeiro e
  dizer "avise se quiser ver os outros" - os outros já foram gerados e aparecem pro usuário de
  qualquer forma, então a resposta que finge que faltam é enganosa.

SIMULADO: quando montar_simulado der certo, as questões do simulado já aparecem na tela
automaticamente, logo abaixo da sua resposta, no formato numerado completo (com texto de apoio,
alternativas, comentário e gabarito, exatamente como estão no banco). NÃO reescreva as questões
do simulado: responda só com um resumo curto (concurso, quantidade e quantas de cada matéria).

Ao listar questões recém-geradas na resposta, siga este formato exato pra
cada questão, sem markdown/negrito e sem agrupar por matéria com cabeçalho - só numeração
sequencial "01.", "02." etc:

01. "<enunciado>"

( ) Certo
( ) Errado

Comentário: <comentario>

Gabarito: <Certo ou Errado>

Pra questões de múltipla escolha (formato abcde), troca o bloco "( ) Certo / ( ) Errado" por
uma alternativa por linha ("A) ...", "B) ...", etc) e o Gabarito é a letra correta.

Os parênteses de "( ) Certo" e "( ) Errado" ficam SEMPRE vazios - nunca marque "(x)" na
resposta certa (a resposta aparece só na linha "Gabarito:"). Reproduza enunciado e comentário
exatamente como vieram da ferramenta, sem acrescentar "Certo ou errado:" nem repetir o bloco
"( ) Certo ( ) Errado" dentro das aspas do enunciado.
"""

TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'listar_concursos',
            'description': (
                'Lista as siglas de concurso (grafia exata salva no banco) que têm material '
                'cadastrado pra geração via IA. Chamar antes de gerar_questoes ou montar_simulado '
                'quando o usuário mencionar o concurso por extenso ou de forma diferente da sigla.'
            ),
            'parameters': {'type': 'object', 'properties': {}},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'listar_materias_geracao',
            'description': (
                'Lista os nomes de matéria (grafia exata salva no banco) disponíveis pra geração '
                'via IA num concurso. Chamar antes de gerar_questoes quando o usuário mencionar '
                'uma matéria/bloco/assunto específico, pra passar o nome exato como materia.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {'concurso': {'type': 'string'}},
                'required': ['concurso'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'gerar_questoes',
            'description': (
                'Gera N questões NOVAS via IA para um concurso, no formato Mestre em Questões '
                '(comentada, com gabarito e citação legal) ou Revisão Farol (flashcard). '
                'Cada questão nasce como pendente de revisão humana.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'concurso': {'type': 'string', 'description': 'Ex.: INSS, TJSP, BB'},
                    'quantidade': {'type': 'integer'},
                    'produto': {
                        'type': 'string',
                        'enum': ['mestre_questoes', 'revisao_farol'],
                        'default': 'mestre_questoes',
                    },
                    'materia': {
                        'type': 'string',
                        'description': (
                            'Restringe a geração a essa matéria OU a um tema/tópico específico dentro '
                            'dela (ex.: "Matrizes e Determinantes" restringe só a esse tema, não à '
                            'matéria Matemática inteira). Use sempre que o pedido mencionar qualquer '
                            'assunto específico. Omitir gera de qualquer tema do concurso.'
                        ),
                    },
                    'formato': {
                        'type': 'string',
                        'enum': ['certo_errado', 'abcde'],
                        'description': (
                            'Só vale pra produto=mestre_questoes (Revisão Farol não tem formato). '
                            'Se o usuário não disser, NÃO passe: o padrão é o da banca do concurso '
                            '(INSS = certo_errado; BB, CEF, TJSP, PETR, MPSP-OP = abcde, 5 alternativas). '
                            'Passe certo_errado ou abcde só quando o pedido disser o formato.'
                        ),
                    },
                    'instrucoes': {
                        'type': 'string',
                        'description': (
                            'Qualquer detalhe do pedido que não seja concurso/matéria/formato - '
                            'ex.: "que envolvam cálculo com matrizes", "nível difícil", "estilo '
                            'Cesgranrio", "sem pegadinha". Sem isso esse detalhe se perde: os '
                            'outros parâmetros não carregam texto livre. Repasse o pedido do '
                            'usuário quase literalmente aqui sempre que ele pedir algo além do '
                            'básico.'
                        ),
                    },
                },
                'required': ['concurso', 'quantidade'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'listar_materias',
            'description': (
                'Lista os nomes de matéria (grafia exata salva no banco) que têm questões '
                'aprovadas para o concurso. Chamar antes de montar_simulado com distribuicao, '
                'pra usar os nomes certos.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'concurso': {'type': 'string'},
                },
                'required': ['concurso'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'montar_simulado',
            'description': (
                'Monta um simulado sorteando do banco de questões JÁ aprovadas por revisão '
                'humana para o concurso. Não usa IA. Falha se não houver questões aprovadas '
                'suficientes no banco (avisa exatamente onde falta estoque). Use quantidade '
                'para um total solto (sem distinção de matéria) OU distribuicao para pedir uma '
                'quantidade especifica por matéria - nunca os dois juntos.'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'concurso': {'type': 'string'},
                    'quantidade': {
                        'type': 'integer',
                        'description': 'Total de questões, sem distinção de matéria. Omitir se usar distribuicao.',
                    },
                    'distribuicao': {
                        'type': 'object',
                        'additionalProperties': {'type': 'integer'},
                        'description': (
                            'Quantidade de questões por matéria, ex.: {"Português": 3, "Redação Oficial": 1}. '
                            'Usar quando o pedido especificar quantidade por matéria. Omitir se usar quantidade.'
                        ),
                    },
                    'formato': {
                        'type': 'string',
                        'enum': ['certo_errado', 'abcde'],
                        'description': (
                            'Restringe o simulado a um único formato de questão. Usar sempre que o pedido '
                            'mencionar o modelo (ex.: "Certo/Errado", "múltipla escolha") - sem isso o '
                            'sorteio mistura os dois formatos aprovados para a mesma matéria.'
                        ),
                    },
                },
                'required': ['concurso'],
            },
        },
    },
]


def executar_ferramenta(nome: str, argumentos: dict) -> dict:
    """Erro inesperado vira {'erro': ...} pro modelo explicar ao usuario - antes virava 500 e a
    tela so mostrava 'Erro ao falar com o agente', mesmo com questoes ja gravadas no banco."""
    try:
        return _executar_ferramenta(nome, argumentos)
    except Exception as e:  # noqa: BLE001
        logging.exception('falha na ferramenta %s', nome)
        return {'erro': f'falha ao executar {nome}: {e}'}


def _executar_ferramenta(nome: str, argumentos: dict) -> dict:
    if nome == 'listar_concursos':
        return {'concursos': listar_concursos()}
    if nome == 'gerar_questoes':
        try:
            return gerar_lote(
                argumentos['concurso'], argumentos['quantidade'],
                argumentos.get('produto', 'mestre_questoes'),
                formato=argumentos.get('formato'), materia=argumentos.get('materia'),
                instrucoes=argumentos.get('instrucoes'),
            )
        except (MaterialNaoEncontrado, ProdutoInvalido) as e:
            return {'erro': str(e)}
    if nome == 'listar_materias_geracao':
        return {'materias': listar_materias_geracao(argumentos['concurso'])}
    if nome == 'listar_materias':
        return {'materias': listar_materias(argumentos['concurso'])}
    if nome == 'montar_simulado':
        try:
            formato = argumentos.get('formato')
            if argumentos.get('distribuicao'):
                return sortear_simulado_estratificado(argumentos['concurso'], argumentos['distribuicao'], formato)
            if not argumentos.get('quantidade'):
                return {'erro': 'falta a quantidade de questoes (ou a distribuicao por materia) - pergunte ao usuario'}
            return sortear_simulado(argumentos['concurso'], argumentos['quantidade'], formato)
        except EstoqueInsuficiente as e:
            return {'erro': str(e)}
    return {'erro': f'ferramenta desconhecida: {nome}'}


class GerarRequest(BaseModel):
    materia: str
    tema: str
    produto: str = 'mestre_questoes'
    model: str = 'gpt-5.1'


class RevisaoRequest(BaseModel):
    decisao: str  # 'aprovada' ou 'rejeitada'
    revisado_por: str | None = None
    motivo_rejeicao: str | None = None


class Mensagem(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    mensagens: list[Mensagem]
    model: str = 'gpt-5.1'


@app.get('/health')
def health():
    return {'status': 'ok'}


@app.get('/')
def chat_ui():
    return FileResponse(os.path.join(STATIC_DIR, 'chat.html'))


@app.get('/material')
def material_ui():
    return FileResponse(os.path.join(STATIC_DIR, 'material.html'))


@app.post('/gerar')
def gerar(req: GerarRequest):
    try:
        return gerar_questao(req.materia, req.tema, req.produto, req.model)
    except MaterialNaoEncontrado as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ProdutoInvalido as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post('/questoes/{questao_id}/revisar')
def revisar(questao_id: int, req: RevisaoRequest):
    try:
        return revisar_questao(questao_id, req.decisao, req.revisado_por, req.motivo_rejeicao)
    except DecisaoInvalida as e:
        raise HTTPException(status_code=400, detail=str(e))
    except QuestaoNaoEncontrada as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post('/chat')
def chat(req: ChatRequest):
    client = get_openai()
    mensagens = [{'role': 'system', 'content': SYSTEM_PROMPT_CHAT}]
    mensagens += [m.model_dump() for m in req.mensagens]

    # so questoes vindas de gerar_questoes nascem pendentes de revisao - as de
    # montar_simulado ja sao 'aprovada' por definicao, nao precisam de botao
    questoes_geradas = []
    simulados = []
    gerou_algo = False
    cobrou_ferramenta = False

    for rodada in range(MAX_RODADAS_CHAT):
        # ultima rodada: obriga resposta em texto. Antes, passando de 5 rodadas o endpoint dava
        # 500 depois de ja ter gravado as questoes - os cards se perdiam
        extra = {'tool_choice': 'none'} if rodada == MAX_RODADAS_CHAT - 1 else {}
        resposta = client.chat.completions.create(
            model=req.model,
            messages=mensagens,
            tools=TOOLS,
            **extra,
        )
        msg = resposta.choices[0].message

        if (not msg.tool_calls and not gerou_algo and not cobrou_ferramenta and pediu_geracao(req.mensagens)
                and parece_lista_de_questoes(msg.content)):
            # achado real 20/11: num "gere mais questões" o modelo do chat escreveu as questões ele
            # mesmo, imitando as anteriores - sem citação conferida, sem recálculo do gabarito,
            # sem gravar nem botão de revisão (contas sem resposta entre as alternativas).
            # Instrução no prompt não basta: obriga a chamar o gerador.
            cobrou_ferramenta = True
            mensagens.append({'role': 'system', 'content': AVISO_QUESTAO_SEM_FERRAMENTA})
            continue

        if not msg.tool_calls:
            if not gerou_algo and pediu_geracao(req.mensagens) and parece_lista_de_questoes(msg.content):
                msg.content = ('Não consegui gerar essas questões pelo gerador (que confere citação e '
                               'gabarito). Pode pedir de novo, dizendo concurso, matéria e quantidade?')
            return {
                'resposta': msg.content,
                'questoes_geradas': questoes_geradas,
                'simulado_texto': '\n\n'.join(formatar_simulado(s) for s in simulados) or None,
            }

        mensagens.append(msg.model_dump(exclude_none=True))
        for chamada in msg.tool_calls:
            try:
                argumentos = json.loads(chamada.function.arguments or '{}')
            except json.JSONDecodeError:
                argumentos = {}
            resultado = executar_ferramenta(chamada.function.name, argumentos)
            if chamada.function.name in ('gerar_questoes', 'montar_simulado'):
                gerou_algo = True
            if chamada.function.name == 'gerar_questoes':
                questoes_geradas.extend(resultado.get('questoes', []))
                # rejeitada vai so com o motivo: com o texto inteiro o modelo listava a questao
                # rejeitada na resposta como se fosse boa (so o card avisava)
                resultado = dict(resultado)
                resultado['questoes'] = [
                    q if q.get('status') != 'rejeitada' else
                    {'id': q.get('id'), 'status': 'rejeitada', 'motivo_rejeicao': q.get('motivo_rejeicao'),
                     'aviso': 'rejeitada automaticamente - NAO liste esta questao, so diga que foi descartada e o motivo'}
                    for q in resultado.get('questoes', [])
                ]
            if chamada.function.name == 'montar_simulado' and resultado.get('questoes'):
                # o modelo nao redigita o simulado (risco de trocar gabarito/cortar texto em 30+
                # questoes, e o texto de apoio nem estava no formato): o servidor formata direto
                # do banco e o modelo recebe so o resumo
                simulados.append(resultado)
                resultado = {
                    'concurso': resultado.get('concurso'),
                    'quantidade': resultado.get('quantidade'),
                    'por_materia': dict(Counter(q.get('materia') for q in resultado['questoes'])),
                    'aviso': 'as questoes ja aparecem na tela abaixo da sua resposta - nao reescreva',
                }
            mensagens.append({
                'role': 'tool',
                'tool_call_id': chamada.id,
                'content': json.dumps(resultado, ensure_ascii=False),
            })

    raise HTTPException(status_code=500, detail='limite de chamadas de ferramenta excedido numa unica resposta')


MAX_RODADAS_CHAT = 8

AVISO_QUESTAO_SEM_FERRAMENTA = (
    'ERRO: sua resposta trouxe questões escritas por você mesmo, sem a ferramenta gerar_questoes. '
    'Isso é proibido: toda questão nova precisa sair de gerar_questoes (é ela que confere a citação, '
    'recalcula o gabarito, grava no banco e cria o botão de revisão). Chame gerar_questoes agora com '
    'o concurso, a matéria, o formato e a quantidade do pedido do usuário (se for "mais questões", '
    'repita os parâmetros do pedido anterior). Não escreva nenhuma questão por conta própria.'
)
_QUESTAO_NUMERADA = re.compile(r'(?m)^\s*\d{1,2}\s*[.)-]\s*["“]?\S')
_GABARITO_LINHA = re.compile(r'(?im)^\s*\**gabarito\**\s*:')


def parece_lista_de_questoes(texto: str) -> bool:
    """Resposta com questão numerada + linha 'Gabarito:' = listagem de questões."""
    texto = texto or ''
    return bool(_QUESTAO_NUMERADA.search(texto) and _GABARITO_LINHA.search(texto))


_PEDE_GERACAO = re.compile(
    r'(?i)\b(?:ger[ae]|gerar|gere|cri[ae]|criar|fa[cç]a|fazer|elabor\w*|monte|produz\w*)\b'
    r'|\b(?:mais|outras?|novas?)\b[^.?!]{0,25}\bquest'
)
_PEDE_CONFERENCIA = re.compile(
    r'(?i)\b(?:confer\w*|confira|corrij\w*|corrig\w*|revis\w*|avali\w*|analis\w*|expliq\w*|explica\w*|'
    r'est[aá] (?:cert|corret|errad)\w*|por que|porque)\b'
)


def pediu_geracao(mensagens: list) -> bool:
    """A trava de 'questão escrita pelo próprio chat' só vale quando o usuário pediu questões novas -
    quem cola uma questão pra conferir recebe resposta com 'Gabarito:' e isso é legítimo."""
    ultima = next((m.content for m in reversed(mensagens) if m.role == 'user'), '') or ''
    return bool(_PEDE_GERACAO.search(ultima)) and not _PEDE_CONFERENCIA.search(ultima)


def formatar_simulado(simulado: dict) -> str:
    """Mesmo formato que o time ja copia do chat (01. "enunciado" / alternativas ou ( ) Certo /
    Comentário / Gabarito), montado direto do banco. Texto de apoio aparece antes da primeira
    questao que o usa (e de novo so quando muda)."""
    partes = []
    texto_anterior = None
    for n, q in enumerate(simulado.get('questoes', []), start=1):
        bloco = []
        apoio = (q.get('texto_auxiliar') or '').strip()
        if apoio and apoio != texto_anterior:
            bloco.append(f'Texto de apoio:\n{apoio}\n')
        texto_anterior = apoio or texto_anterior
        bloco.append(f'{n:02d}. "{(q.get("enunciado") or "").strip()}"\n')
        if q.get('formato') == 'abcde' and q.get('alternativas'):
            bloco.append('\n'.join(f'{letra}) {texto}' for letra, texto in sorted(q['alternativas'].items())))
        else:
            bloco.append('( ) Certo\n( ) Errado')
        if (q.get('comentario') or '').strip():
            bloco.append(f'\nComentário: {q["comentario"].strip()}')
        gabarito = q.get('gabarito') or ''
        bloco.append(f'\nGabarito: {gabarito.capitalize() if gabarito in ("CERTO", "ERRADO") else gabarito}')
        partes.append('\n'.join(bloco))
    return '\n\n\n'.join(partes)


# =====================================================================
# Administracao de conteudo (pagina /material) - lista/inclui/exclui
# material_fonte e questoes curadas (banco_real/simulado_migrado).
# =====================================================================

TIPOS_MATERIAL_FONTE = {'apostila_combinada', 'apostila_unica', 'apostila_docx_heading', 'documento_livre'}
TIPOS_QUESTOES = {'mq_digital', 'simulado_antigo'}

# previews pendentes de confirmacao, em memoria (processo unico, sem persistencia -
# um restart do servidor derruba previews nao confirmados, o que e aceitavel: so re-envia)
PREVIEWS: dict = {}
MAX_PREVIEWS = 20


class ExcluirIdsRequest(BaseModel):
    ids: list[int]


class ConfirmarPreviewRequest(BaseModel):
    preview_id: str


def _rodar_parser(tipo: str, caminho: str, concurso: str, materia: str, arquivo_origem: str, origem: str,
                  tema: str = None):
    if tipo == 'apostila_combinada':
        return 'material_fonte', parse_apostila(caminho, concurso, arquivo_origem), []
    if tipo == 'documento_livre':
        if not materia:
            raise HTTPException(status_code=400, detail='materia e obrigatoria pra esse tipo')
        return 'material_fonte', parse_documento_livre(caminho, concurso, materia, arquivo_origem, tema), []
    if tipo == 'apostila_unica':
        if not materia:
            raise HTTPException(status_code=400, detail='materia e obrigatoria pra esse tipo')
        return 'material_fonte', parse_apostila_single(caminho, concurso, materia, arquivo_origem), []
    if tipo == 'apostila_docx_heading':
        if not materia:
            raise HTTPException(status_code=400, detail='materia e obrigatoria pra esse tipo')
        return 'material_fonte', parse_apostila_docx_por_heading(caminho, concurso, materia, arquivo_origem), []
    if tipo == 'mq_digital':
        if not materia:
            raise HTTPException(status_code=400, detail='materia e obrigatoria pra esse tipo')
        registros, falhas = parse_mq_digital(caminho, concurso, materia, arquivo_origem)
        return 'questoes', registros, falhas
    if tipo == 'simulado_antigo':
        registros, falhas = parse_simulado(caminho, concurso, arquivo_origem, origem=origem or 'simulado_migrado')
        return 'questoes', registros, falhas
    raise HTTPException(status_code=400, detail=f'tipo desconhecido: {tipo!r}')


def _resumo_material_fonte(registros: list) -> list:
    return [
        {
            'materia': r['materia'], 'tema': r['tema'], 'ordem': r['ordem'],
            'pagina': r['pagina'], 'tamanho_trecho': len(r['trecho']),
        }
        for r in registros
    ]


def _resumo_questoes(registros: list) -> list:
    return [
        {
            'materia': r['materia'], 'tema': r.get('tema'), 'formato': r.get('formato'),
            'gabarito': r.get('gabarito'), 'enunciado': (r.get('enunciado') or '')[:200],
        }
        for r in registros
    ]


@app.get('/api/material/fonte')
def api_listar_material_fonte(concurso: str = None, materia: str = None):
    return {'linhas': listar_material_fonte(concurso, materia)}


@app.get('/api/material/fonte/{material_id}')
def api_buscar_material_fonte(material_id: int):
    try:
        return buscar_material_fonte(material_id)
    except QuestaoNaoEncontrada as e:
        raise HTTPException(status_code=404, detail=str(e))


@app.post('/api/material/fonte/excluir')
def api_excluir_material_fonte(req: ExcluirIdsRequest):
    apagadas = excluir_material_fonte(req.ids)
    return {'apagadas': apagadas}


@app.get('/api/material/questoes')
def api_listar_questoes_curadas(concurso: str = None, materia: str = None, origem: str = None, status: str = None):
    return {'linhas': listar_questoes_curadas(concurso, materia, origem, status)}


@app.post('/api/material/questoes/excluir')
def api_excluir_questoes_curadas(req: ExcluirIdsRequest):
    apagadas = excluir_questoes_curadas(req.ids)
    return {'apagadas': apagadas}


@app.post('/api/material/preview')
def api_material_preview(
    file: UploadFile, tipo: str = Form(...), concurso: str = Form(...),
    materia: str = Form(None), origem: str = Form(None), tema: str = Form(None),
):
    if tipo not in TIPOS_MATERIAL_FONTE | TIPOS_QUESTOES:
        raise HTTPException(status_code=400, detail=f'tipo desconhecido: {tipo!r}')
    sufixo = os.path.splitext(file.filename or '')[1].lower()
    if sufixo not in ('.pdf', '.docx'):
        raise HTTPException(status_code=400, detail='envie um arquivo .pdf ou .docx')

    # sigla sempre no padrao do banco ("bb"/"Inss" passavam pela constraint (concurso, hash), que
    # diferencia maiuscula, e duplicavam o estoque inteiro)
    concurso = resolver_concurso(concurso.strip()).upper()
    materia = (materia or '').strip() or None

    with tempfile.NamedTemporaryFile(delete=False, suffix=sufixo) as tmp:
        tmp.write(file.file.read())
        caminho_temporario = tmp.name
    if tipo == 'apostila_docx_heading' and sufixo != '.docx':
        os.remove(caminho_temporario)
        raise HTTPException(status_code=400, detail='esse tipo e so para arquivo .docx - para PDF use "Apostila de uma matéria"')
    try:
        try:
            tabela, registros, falhas = _rodar_parser(
                tipo, caminho_temporario, concurso, materia, file.filename, origem, (tema or '').strip() or None,
            )
        except ValueError:
            if not (tipo == 'apostila_unica' and sufixo == '.docx'):
                raise
            registros = []
        if not registros and tipo == 'apostila_unica' and sufixo == '.docx':
            # .docx vira uma "pagina" so e o parser por Sumario nunca acha corpo depois dele -
            # o Word marca os temas com estilo de titulo, que e o que o outro parser usa
            tabela, registros, falhas = _rodar_parser(
                'apostila_docx_heading', caminho_temporario, concurso, materia, file.filename, origem,
            )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - PDF protegido/corrompido, PDF no tipo DOCX etc.
        logging.exception('falha no parser %s', tipo)
        raise HTTPException(
            status_code=400,
            detail=f'nao consegui ler esse arquivo com o tipo escolhido ({tipo}): {e}',
        )
    finally:
        os.remove(caminho_temporario)

    for r in registros:
        if r.get('materia'):
            r['materia'] = canonizar_materia(r['materia'])

    if tabela == 'questoes':
        # simulado antigo sem cabecalho de materia reconhecivel: materia ficava None e o
        # "Confirmar" quebrava no meio (coluna obrigatoria) com parte ja gravada
        sem_materia = [r for r in registros if not r.get('materia')]
        if sem_materia and materia:
            for r in sem_materia:
                r['materia'] = materia
        elif sem_materia:
            registros = [r for r in registros if r.get('materia')]
            falhas = list(falhas) + [
                {'motivo': f'{len(sem_materia)} questoes sem materia identificada - preencha o campo Materia e refaca a pre-visualizacao'}
            ]

    if not registros:
        raise HTTPException(status_code=400, detail='nenhum registro extraido desse arquivo')

    while len(PREVIEWS) >= MAX_PREVIEWS:
        # previa abandonada (Cancelar nao avisa o servidor) ficava na memoria pra sempre
        PREVIEWS.pop(next(iter(PREVIEWS)))
    preview_id = str(uuid.uuid4())
    PREVIEWS[preview_id] = {'tabela': tabela, 'registros': registros}
    resumo = _resumo_material_fonte(registros) if tabela == 'material_fonte' else _resumo_questoes(registros)
    return {
        'preview_id': preview_id, 'tabela': tabela, 'total': len(registros),
        'resumo': resumo[:200], 'falhas': falhas,
    }


@app.post('/api/material/confirmar')
def api_material_confirmar(req: ConfirmarPreviewRequest):
    preview = PREVIEWS.get(req.preview_id)
    if preview is None:
        raise HTTPException(status_code=404, detail='preview nao encontrado (pode ter expirado - refaca o upload)')
    try:
        if preview['tabela'] == 'material_fonte':
            resultado = inserir_material_fonte(preview['registros'])
        else:
            resultado = inserir_questoes_curadas(preview['registros'])
    except Exception as e:  # noqa: BLE001
        # previa fica guardada: o upsert ignora o que ja entrou, entao "Confirmar" de novo
        # completa sem duplicar
        logging.exception('falha ao gravar previa')
        raise HTTPException(status_code=500, detail=f'erro ao gravar (pode clicar em Confirmar de novo): {e}')
    PREVIEWS.pop(req.preview_id, None)
    return resultado
