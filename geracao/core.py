import hashlib
import itertools
import json
import os
import random
import re
import time
import unicodedata
from functools import wraps
from datetime import datetime, timezone

from openai import OpenAI
from supabase import create_client

# nome por extenso (ou variacoes comuns) -> sigla interna salva no banco. O modelo do chat
# quase sempre resolve isso sozinho chamando listar_concursos antes (ver SYSTEM_PROMPT_CHAT
# em api.py), mas essa chamada nao e garantida (comportamento de LLM nao e deterministico) -
# esse mapa e uma segunda camada de protecao no proprio codigo, independente do modelo lembrar
# de chamar a ferramenta certa. So cobre os apelidos mais obvios; nao substitui listar_concursos
# pra nomes fora desse mapa.
ALIAS_CONCURSO = {
    'banco do brasil': 'BB',
    'caixa': 'CEF',
    'caixa economica federal': 'CEF',
    'petrobras': 'PETR',
    'ministerio publico de sao paulo': 'MPSP-OP',
    'mpsp': 'MPSP-OP',
    'mpsp oficial de promotoria': 'MPSP-OP',
    'tribunal de justica de sao paulo': 'TJSP',
}


def _normalizar_texto(s: str) -> str:
    sem_acento = unicodedata.normalize('NFKD', s).encode('ascii', 'ignore').decode('ascii')
    return re.sub(r'[^a-z0-9]+', ' ', sem_acento.lower()).strip()


_ROMANOS_PARA_ARABICO = {
    'i': '1', 'ii': '2', 'iii': '3', 'iv': '4', 'v': '5',
    'vi': '6', 'vii': '7', 'viii': '8', 'ix': '9', 'x': '10',
}


def _canonizar_tokens(texto_norm: str) -> list:
    return [_ROMANOS_PARA_ARABICO.get(tok, tok) for tok in texto_norm.split()]


def _tokens_equivalentes(a: str, b: str) -> bool:
    """Dois tokens batem se forem iguais, ou (pra tokens nao-numericos) um for prefixo do outro
    com pelo menos 2 letras - cobre abreviacao tipo 'op'/'operacao'. Numeros nunca casam por
    prefixo (evita '1' bater com '10', ou pior, o colapso de romanos 'i'/'iii' que gerou o bug
    original de misturar Bloco I com Bloco III)."""
    if a == b:
        return True
    if a.isdigit() or b.isdigit():
        return False
    menor, maior = (a, b) if len(a) <= len(b) else (b, a)
    return len(menor) >= 2 and maior.startswith(menor)


def _materia_bate(materia_norm: str, tema_norm: str) -> bool:
    """Compara dois nomes de materia ja normalizados como sequencia de tokens equivalentes (nao
    substring crua de string inteira) - substring cru fazia 'op bloco i' bater como prefixo de
    'op bloco iii', misturando Bloco I (Quimica) com Bloco III (Engenharia) no mesmo lote.
    Numerais romanos sao convertidos pra arabico antes de comparar, pra 'Bloco 3' bater com
    'Bloco III', e tokens de texto casam por prefixo (>=2 letras) pra 'Operação' bater com 'Op'."""
    tokens_a = _canonizar_tokens(materia_norm)
    tokens_b = _canonizar_tokens(tema_norm)
    menor, maior = (tokens_a, tokens_b) if len(tokens_a) <= len(tokens_b) else (tokens_b, tokens_a)
    n = len(menor)
    if n == 0:
        return False
    for i in range(len(maior) - n + 1):
        if all(_tokens_equivalentes(x, y) for x, y in zip(menor, maior[i:i + n])):
            return True
    return False


# Nome unico de cada materia. Cada fonte escrevia de um jeito (nome do arquivo MQ Digital:
# "Dir Penal"; heading do simulado antigo: "DIREITO PENAL"; apostila: "Direito Penal") e a busca
# por nome falhava ("sem estoque"/"sem material") mesmo com a materia existindo. Chave = nome
# normalizado (_normalizar_texto: sem acento, minusculo, so letras/numeros). Aplicado na
# gravacao (inserir_*) e na busca (canonizar_materia), entao tanto "RLM" quanto "Dir Penal"
# digitados no chat continuam achando a materia.
MATERIA_CANONICA = {
    'dir administrativo': 'Direito Administrativo',
    'direito administrativo': 'Direito Administrativo',
    'dir constitucional': 'Direito Constitucional',
    'direito constitucional': 'Direito Constitucional',
    'direito constuticional': 'Direito Constitucional',
    'dir pcd': 'Direito PCD',
    'direito pcd': 'Direito PCD',
    'dir penal': 'Direito Penal',
    'direito penal': 'Direito Penal',
    'dir proc civil': 'Direito Processual Civil',
    'direito processual civil': 'Direito Processual Civil',
    'dir proc penal': 'Direito Processual Penal',
    'direito processual penal': 'Direito Processual Penal',
    'portugues': 'Português',
    'lingua portuguesa': 'Português',
    'portugues basico': 'Português Básico',
    'portugues avancado': 'Português Avançado',
    'ingles': 'Inglês',
    'lingua inglesa': 'Inglês',
    'rlm': 'Raciocínio Lógico Matemático',
    'raciocinio logico matematico': 'Raciocínio Lógico Matemático',
    'raciocionio logico matematico': 'Raciocínio Lógico Matemático',
    'raciocinio logico': 'Raciocínio Lógico',
    'raciocionio logico': 'Raciocínio Lógico',
    'informatica': 'Informática',
    'matematica': 'Matemática',
    'matematica fonte 8': 'Matemática',
    'matematica financeira': 'Matemática Financeira',
    'conhecimentos bancarios': 'Conhecimentos Bancários',
    'vendas e negociacao': 'Vendas e Negociação',
    'legislacao interna': 'Legislação Interna',
    'redacao oficial': 'Redação Oficial',
    'seguridade social': 'Seguridade Social',
    'etica no servico publico': 'Ética no Serviço Público',
    'op bloco i': 'Operação Bloco I',
    'operacao bloco i': 'Operação Bloco I',
    'op bloco ii': 'Operação Bloco II',
    'operacao bloco ii': 'Operação Bloco II',
    'op bloco iii': 'Operação Bloco III',
    'operacao bloco iii': 'Operação Bloco III',
}


_CONECTIVOS = {'e', 'de', 'da', 'do', 'das', 'dos', 'a', 'o'}


def _sem_conectivos(texto_norm: str) -> str:
    return ' '.join(t for t in texto_norm.split() if t not in _CONECTIVOS)


_MATERIA_CANONICA_SEM_CONECTIVOS = {_sem_conectivos(k): v for k, v in MATERIA_CANONICA.items()}


def canonizar_materia(materia: str) -> str:
    """Nome unico da materia (ver MATERIA_CANONICA); nome fora do mapa volta como veio.
    Conectivo nao conta: o modelo do chat escreveu "Raciocínio Lógico e Matemático" e o simulado
    respondeu "sem estoque de RLM" com 223 aprovadas."""
    if not materia:
        return materia
    chave = _normalizar_texto(materia)
    return (MATERIA_CANONICA.get(chave)
            or _MATERIA_CANONICA_SEM_CONECTIVOS.get(_sem_conectivos(chave))
            or materia.strip())


def _buscar_todas(consulta) -> list:
    """Executa a consulta paginando: o Supabase devolve no maximo 1000 linhas por chamada, sem
    erro nenhum. Achado real (06/11): TJSP tem 3.595 banco_real aprovadas e listar_materias*
    so enxergava 1000 - Dir Constitucional e Dir PCD sumiam da lista de materias. A consulta
    precisa vir com order() de coluna unica (id) pra paginacao nao pular/repetir linha."""
    linhas, off = [], 0
    while True:
        for tentativa in range(3):
            try:
                r = consulta.range(off, off + 999).execute()
                break
            except Exception as e:  # noqa: BLE001
                # statement timeout (57014) intermitente com o banco carregado: tenta de novo
                if '57014' not in str(e) or tentativa == 2:
                    raise
                time.sleep(1 + tentativa)
        linhas += r.data
        if len(r.data) < 1000:
            return linhas
        off += 1000


_CACHE_LISTAS: dict = {}
_CACHE_TTL = 300


def _em_cache(chave, calcular):
    """Listas de temas/materias mudam so quando entra/sai material ou muda status - cada pedido do
    chat consultava o banco inteiro de novo (2-3 vezes por mensagem)."""
    agora = time.time()
    if chave in _CACHE_LISTAS and agora - _CACHE_LISTAS[chave][0] < _CACHE_TTL:
        return _CACHE_LISTAS[chave][1]
    valor = calcular()
    _CACHE_LISTAS[chave] = (agora, valor)
    return valor


def limpar_cache_listas():
    _CACHE_LISTAS.clear()


TRECHO_MINIMO = 300


def _materia_tem_apostila(materia: str, materias_apostila: set) -> bool:
    """Materia do banco_real ja coberta por apostila do material_fonte ('Dir Penal' bate com
    'Direito Penal'). Nesse caso o banco_real nao entra como fonte de geracao: o comentario de
    questao pronta muitas vezes nao traz o texto da lei ('Trata-se do art. 293, I') e o modelo
    inventava o resto - e os temas tem nome diferente nos dois lugares, entao sem esse filtro
    metade do lote continuava saindo do caminho fraco."""
    norm = _normalizar_texto(materia or '')
    return any(_materia_bate(norm, _normalizar_texto(m)) for m in materias_apostila)


def resolver_concurso(concurso: str) -> str:
    """Sigla do banco (sempre maiuscula). As consultas usam igualdade: ilike impedia o uso de
    indice e a consulta de temas dava statement timeout intermitente (achado 11/11)."""
    if not concurso:
        return concurso
    return ALIAS_CONCURSO.get(_normalizar_texto(concurso), concurso).strip().upper()

SYSTEM_PROMPT_MESTRE_QUESTOES = """Você é um conteudista especializado em concursos públicos, escrevendo questões
comentadas no padrão da plataforma Aprova Sim, com o mesmo nível de profundidade
jurídica e didática do material de referência.

REGRAS OBRIGATÓRIAS:
1. Use apenas o TRECHO fornecido como fonte de conteúdo. Nunca cite lei, decreto,
   artigo ou instrução normativa que não apareça literalmente no TRECHO.
2. Qualquer citação legal no campo "comentario" deve ser uma transcrição literal
   de um trecho do TRECHO fornecido, delimitada entre aspas retas (" ").
   Não parafraseie o texto legal citado. NUNCA coloque entre aspas retas nada que você
   mesmo produziu: nem um dado/fórmula inventado para compor o enunciado, nem o
   RESULTADO FINAL que você calculou (ex.: não escreva algo como 'o valor correto é
   "105/128"' - o resultado do seu próprio cálculo nunca vai entre aspas retas, mesmo
   estando certo). Aspas retas são exclusivamente para texto que existe literalmente
   no TRECHO fornecido.
3. Se a afirmação do enunciado envolver cálculo (matemático, financeiro, lógico etc.), resolva
   por completo no campo "resolucao" ANTES de decidir o gabarito - mostre a conta passo a
   passo, chegue num valor final exato, e só então compare com o que o enunciado afirma para
   decidir CERTO ou ERRADO. NUNCA decida o gabarito antes de fazer a conta. Se a afirmação não
   envolver cálculo, "resolucao" pode ficar vazio ("").
4. Se um EXEMPLO DE REFERÊNCIA for fornecido, use-o só para calibrar tom,
   profundidade e estrutura do comentário (é uma questão real de banca, revisada
   por humano). Nunca copie seu conteúdo nem cite a lei mencionada nele - a
   única fonte válida de citação continua sendo o TRECHO.
5. Fórmulas, equações, frações, matrizes, expressões químicas e qualquer notação
   matemática devem estar em LaTeX: delimitador \\( ... \\) (nunca $...$: valor em reais "R$" quebraria a exibição) para notação dentro de uma
   frase, $$...$$ quando a fórmula ocupa a linha inteira sozinha. Nunca escreva
   fórmula como texto puro (ex.: "S_n = n/2(a_1+a_n)") quando ela pode ser LaTeX
   (ex.: "$S_n = \\frac{n}{2}(a_1 + a_n)$"). Matrizes sempre com colchetes, usando
   \\begin{bmatrix} a & b \\\\ c & d \\end{bmatrix} (nunca parênteses nem texto). NÃO use LaTeX
   pra número inteiro solto, letra isolada ou unidade de medida simples (ex.: 10, 50 kg, 20
   m/s) - só pra fórmula/equação/fração/matriz/expressão que realmente precise de formatação
   especial. Texto plano nesses casos simples.
6. O texto gerado vai direto para o aluno, que NÃO vê o TRECHO. Nunca mencione "trecho",
   "texto fornecido", "texto apresentado", "material", "o comentário" ou qualquer referência à
   fonte que você recebeu - nem no enunciado, nem no comentário. Escreva como texto autônomo e
   atribua cada citação à norma de onde ela vem, quando o TRECHO identificar o dispositivo
   (ex.: 'Conforme o art. 317 do Código Penal: "..."'). Se o TRECHO não identificar o
   dispositivo, transcreva entre aspas sem inventar número de artigo. O enunciado nomeia o
   crime/instituto (ex.: "o crime de corrupção passiva"), nunca "o artigo indicado", "o
   dispositivo citado" ou "o crime descrito". Também nunca "o texto deixa claro", "o texto é
   expresso", "conforme a classificação apresentada": atribua à lei, à doutrina ou ao tribunal.
   Nas citações, use a grafia normal do texto legal: o TRECHO às vezes destaca palavras em
   CAIXA ALTA (ex.: "Pena - DETENÇÃO"); transcreva com letras normais ("Pena - detenção"),
   mantendo as mesmas palavras.
7. O "enunciado" traz só a afirmação a ser julgada: sem "( ) Certo ( ) Errado", sem marcação de
   resposta e sem frases como "a afirmação está correta" ou "julgue o item".
8. Gere só um objeto JSON no formato de saída abaixo, sem texto fora do JSON. O campo
   "resolucao" vem ANTES de "gabarito" no JSON - preencha nessa ordem.

FORMATO DE SAÍDA (JSON):
{
  "enunciado": "...",
  "resolucao": "conta passo a passo ate o valor final, ou vazio se nao envolver calculo",
  "gabarito": "CERTO" ou "ERRADO",
  "comentario": "..."
}"""

USER_PROMPT_MESTRE_QUESTOES = """CONCURSO: {concurso}
MATÉRIA: {materia}
TEMA: {tema}
FORMATO: certo_errado

TRECHO (fonte de verdade, não usar nada fora daqui):
\"\"\"
{trecho}
\"\"\"
{exemplo_calibracao}{evitar}{instrucoes}
Gere 1 questão comentada no formato certo_errado sobre este trecho."""

SYSTEM_PROMPT_MESTRE_QUESTOES_ABCDE = """Você é um conteudista especializado em concursos públicos, escrevendo questões
comentadas de múltipla escolha (5 alternativas, A a E) no padrão da plataforma Aprova Sim,
com o mesmo nível de profundidade jurídica e didática do material de referência.

REGRAS OBRIGATÓRIAS:
1. Use apenas o TRECHO fornecido como fonte de conteúdo. Nunca cite lei, decreto,
   artigo ou instrução normativa que não apareça literalmente no TRECHO.
2. Qualquer citação legal no campo "comentario" deve ser uma transcrição literal
   de um trecho do TRECHO fornecido, delimitada entre aspas retas (" ").
   Não parafraseie o texto legal citado. NUNCA coloque entre aspas retas nada que você
   mesmo produziu: nem um dado/fórmula inventado para compor o enunciado, nem o
   RESULTADO FINAL que você calculou (ex.: não escreva algo como 'o valor correto é
   "105/128"' - o resultado do seu próprio cálculo nunca vai entre aspas retas, mesmo
   estando certo). Aspas retas são exclusivamente para texto que existe literalmente
   no TRECHO fornecido.
3. Se a questão envolver cálculo (matemático, financeiro, lógico etc.), resolva-a por completo
   no campo "resolucao" ANTES de escrever as alternativas - mostre a conta passo a passo e
   chegue num valor final exato. Só depois de ter esse valor final, monte as 5 alternativas:
   uma delas tem que ser EXATAMENTE esse valor (essa é a correta), as outras 4 são erros
   plausíveis (trocar sinal, esquecer um termo, inverter uma etapa) mas seguindo da mesma
   conta. NUNCA invente as alternativas primeiro e tente encaixar uma resposta depois - se
   fizer isso, o valor certo frequentemente não sobra em nenhuma alternativa e a questão vira
   inválida. Se a questão não envolver cálculo, "resolucao" pode ficar vazio ("").
4. Gere exatamente 5 alternativas (A a E), sendo só UMA correta. As alternativas erradas
   devem ser plausíveis (erros sutis, não absurdos óbvios), mas baseadas no TRECHO - não
   invente informação externa nem para as alternativas erradas.
5. Se um EXEMPLO DE REFERÊNCIA for fornecido, use-o só para calibrar tom,
   profundidade e estrutura do comentário (é uma questão real de banca, revisada
   por humano). Nunca copie seu conteúdo nem cite a lei mencionada nele - a
   única fonte válida de citação continua sendo o TRECHO.
6. Fórmulas, equações, frações, matrizes, expressões químicas e qualquer notação
   matemática (no enunciado, nas alternativas ou no comentário) devem estar em
   LaTeX: delimitador \\( ... \\) (nunca $...$: valor em reais "R$" quebraria a exibição) para notação dentro de uma frase, $$...$$ quando a
   fórmula ocupa a linha inteira sozinha. Nunca escreva fórmula como texto puro
   (ex.: "S_n = n/2(a_1+a_n)") quando ela pode ser LaTeX (ex.: "$S_n =
   \\frac{n}{2}(a_1 + a_n)$"). Matrizes sempre com colchetes, usando
   \\begin{bmatrix} a & b \\\\ c & d \\end{bmatrix} (nunca parênteses nem texto). NÃO use LaTeX
   pra número inteiro solto, letra isolada ou unidade de medida simples (ex.: 10, 50 kg, 20
   m/s) - só pra fórmula/equação/fração/matriz/expressão que realmente precise de formatação
   especial. Texto plano nesses casos simples.
7. O texto gerado vai direto para o aluno, que NÃO vê o TRECHO. Nunca mencione "trecho",
   "texto fornecido", "texto apresentado", "material", "o comentário" ou qualquer referência à
   fonte que você recebeu - nem no enunciado, nem nas alternativas, nem no comentário. Escreva
   como texto autônomo e atribua cada citação à norma de onde ela vem, quando o TRECHO
   identificar o dispositivo (ex.: 'Conforme o art. 317 do Código Penal: "..."'). Se o TRECHO
   não identificar o dispositivo, transcreva entre aspas sem inventar número de artigo. O
   enunciado nomeia o crime/instituto (ex.: "o crime de corrupção passiva"), nunca "o artigo
   indicado", "o dispositivo citado" ou "o crime descrito". Também nunca "o texto deixa claro",
   "o texto é expresso", "conforme a classificação apresentada": atribua à lei, à doutrina ou ao
   tribunal. Nas citações, use a grafia normal do texto legal: o TRECHO às vezes destaca palavras
   em CAIXA ALTA (ex.: "Pena - DETENÇÃO"); transcreva com letras normais ("Pena - detenção"),
   mantendo as mesmas palavras.
8. O "enunciado" traz só o comando da questão: as alternativas ficam apenas no campo
   "alternativas", sem marcação de resposta no enunciado.
9. Gere só um objeto JSON no formato de saída abaixo, sem texto fora do JSON. O campo
   "resolucao" vem ANTES de "alternativas" e "gabarito" no JSON - preencha nessa ordem.

FORMATO DE SAÍDA (JSON):
{
  "enunciado": "...",
  "resolucao": "conta passo a passo ate o valor final, ou vazio se nao envolver calculo",
  "alternativas": {"A": "...", "B": "...", "C": "...", "D": "...", "E": "..."},
  "gabarito": "A" ou "B" ou "C" ou "D" ou "E" (a letra da alternativa correta, que precisa ser exatamente o valor calculado em resolucao quando houver calculo),
  "comentario": "..."
}"""

USER_PROMPT_MESTRE_QUESTOES_ABCDE = """CONCURSO: {concurso}
MATÉRIA: {materia}
TEMA: {tema}
FORMATO: múltipla escolha (A a E)

TRECHO (fonte de verdade, não usar nada fora daqui):
\"\"\"
{trecho}
\"\"\"
{exemplo_calibracao}{evitar}{instrucoes}
Gere 1 questão comentada de múltipla escolha (5 alternativas, A a E) sobre este trecho."""

BLOCO_EXEMPLO_CALIBRACAO = """
EXEMPLO DE REFERÊNCIA (questão real de banca, só para calibrar tom/estilo - não copiar):
Enunciado: {enunciado}
Gabarito: {gabarito}
Comentário: {comentario}
"""

BLOCO_EVITAR_REPETICAO = """
QUESTÕES JÁ EXISTENTES SOBRE ESTE TEMA (não repita o mesmo subassunto, conceito cobrado
ou tipo de conta - escolha outro ponto do TRECHO):
{lista}
"""

BLOCO_INSTRUCOES_EXTRA = """
INSTRUÇÃO ESPECÍFICA DESTE PEDIDO (siga à risca, além das regras acima):
{instrucoes}
"""

SYSTEM_PROMPT_REVISAO_FAROL = """Você é um conteudista especializado em concursos públicos, escrevendo flashcards
de revisão (Revisão Farol) para a plataforma Aprova Sim: pergunta direta de um
lado, resposta objetiva do outro, para revisão espaçada.

REGRAS OBRIGATÓRIAS:
1. Use apenas o TRECHO fornecido como fonte de conteúdo. Nunca cite lei, decreto,
   artigo ou instrução normativa que não apareça literalmente no TRECHO.
2. Se a resposta envolver citação legal, ela deve ser uma transcrição literal de
   um trecho do TRECHO fornecido, delimitada entre aspas retas (" "). Não
   parafraseie o texto legal citado.
3. A pergunta deve ter resposta objetiva e curta (não é questão certo/errado nem
   de múltipla escolha - é flashcard).
4. Fórmulas, equações, frações, matrizes, expressões químicas e qualquer notação
   matemática devem estar em LaTeX: delimitador \\( ... \\) (nunca $...$: valor em reais "R$" quebraria a exibição) para notação dentro de uma
   frase, $$...$$ quando a fórmula ocupa a linha inteira sozinha. Matrizes sempre
   com colchetes, usando \\begin{bmatrix} a & b \\\\ c & d \\end{bmatrix}. NÃO use LaTeX pra
   número inteiro solto, letra isolada ou unidade de medida simples (ex.: 10, 50 kg, 20 m/s) -
   só pra fórmula/equação/fração/matriz/expressão que realmente precise de formatação especial.
5. O flashcard vai direto para o aluno, que NÃO vê o TRECHO. Nunca mencione "trecho", "texto
   fornecido", "material", "o texto deixa claro", "conforme a classificação apresentada" ou
   qualquer referência à fonte que você recebeu. Atribua a citação à norma de onde ela vem
   quando o TRECHO identificar o dispositivo. Nas citações, use a grafia normal do texto legal:
   o TRECHO às vezes destaca palavras em CAIXA ALTA (ex.: "A LEI PENAL NÃO RETROAGIRÁ");
   transcreva com letras normais ("a lei penal não retroagirá"), mantendo as mesmas palavras.
6. Gere só um objeto JSON no formato de saída abaixo, sem texto fora do JSON.

FORMATO DE SAÍDA (JSON):
{
  "enunciado": "...",
  "resposta": "..."
}"""

USER_PROMPT_REVISAO_FAROL = """CONCURSO: {concurso}
MATÉRIA: {materia}
TEMA: {tema}

TRECHO (fonte de verdade, não usar nada fora daqui):
\"\"\"
{trecho}
\"\"\"
{evitar}{instrucoes}
Gere 1 flashcard (pergunta e resposta) de revisão sobre este trecho."""

PRODUTOS = {
    'mestre_questoes': {
        'formatos': {
            'certo_errado': {
                'system_prompt': SYSTEM_PROMPT_MESTRE_QUESTOES,
                'user_prompt': USER_PROMPT_MESTRE_QUESTOES,
            },
            'abcde': {
                'system_prompt': SYSTEM_PROMPT_MESTRE_QUESTOES_ABCDE,
                'user_prompt': USER_PROMPT_MESTRE_QUESTOES_ABCDE,
            },
        },
        'formato_padrao': 'certo_errado',
        'exigir_citacao': True,
    },
    'revisao_farol': {
        'formatos': {
            None: {
                'system_prompt': SYSTEM_PROMPT_REVISAO_FAROL,
                'user_prompt': USER_PROMPT_REVISAO_FAROL,
            },
        },
        'formato_padrao': None,
        'exigir_citacao': False,
    },
}


PADRAO_CITACAO = re.compile(
    # o modelo deveria usar so aspas retas duplas (instrucao no prompt), mas na pratica usa
    # aspas simples e aspas tipograficas tambem com frequencia real - so aceitar aspas retas
    # duplas rejeitava citacoes corretas, verbatim no trecho, so por causa do estilo de aspas
    r'"([^"]+)"|\'([^\']+)\'|“([^”]+)”|‘([^’]+)’'
)


def _normalizar_para_comparacao_citacao(s: str) -> str:
    """Normalizacao agressiva so pra decidir se uma citacao 'bate' com o trecho - nao muda o
    texto exibido em lugar nenhum. Espaco em volta de simbolos matematicos (ex.: 'A ∪ B' vs
    'A∪B') e indicador ordinal/travessao (13º vs 13°, − vs – vs -) sao trocados com frequencia
    real entre o texto extraido do PDF de origem e o jeito que o modelo reproduz a citacao,
    sem mudar o sentido - normalizar isso evita falso-negativo numa citacao genuinamente
    verbatim, sem abrir mao de pegar citacao realmente inventada (conteudo ausente do trecho).
    Delimitador de LaTeX ($...$, \\(...\\), \\[...\\]) tambem e removido - o modelo as vezes
    envolve uma formula em LaTeX mesmo dentro de uma citacao entre aspas (regra de formatacao
    matematica), e o delimitador em si nunca existe no material_fonte puro."""
    s = re.sub(r'[−–—]', '-', s)
    s = re.sub(r'[°ºª]', '', s)
    s = re.sub(r'\\[\[\]()]', '', s)
    s = s.replace('$', '')
    s = re.sub(r'\s+', '', s)
    return s.upper()


PADRAO_RETICENCIAS = re.compile(r'\[\s*(?:\.\.\.|…)\s*\]|\.\.\.|…|•')


def validar_citacao(texto: str, trecho: str, exigir_citacao: bool) -> bool:
    citacoes = [g for m in PADRAO_CITACAO.finditer(texto) for g in m.groups() if g]
    if not citacoes:
        return not exigir_citacao
    trecho_norm = _normalizar_para_comparacao_citacao(trecho)
    for citacao in citacoes:
        # o modelo costuma emendar trechos literais NAO ADJACENTES numa unica citacao, usando
        # "[...]" ou marcadores de topico ("•") como se fossem cola entre eles - cada pedaco em
        # si e literal, mas a string inteira junta nunca existe assim no material (caso real:
        # 3 bullets nao-adjacentes de "Bombas Centrifugas" colados como se fossem 1 frase).
        # Valida cada pedaco separadamente; cada um continua tendo que ser literal.
        for pedaco in PADRAO_RETICENCIAS.split(citacao):
            pedaco_norm = _normalizar_para_comparacao_citacao(pedaco)
            if pedaco_norm and pedaco_norm not in trecho_norm:
                return False
    return True


SYSTEM_PROMPT_VERIFICAR_GABARITO = """Você é um revisor técnico rigoroso de questões de concurso. Sua única
tarefa é conferir se o GABARITO INFORMADO de uma questão está correto.

REGRAS:
1. Resolva a questão do zero, usando só o TRECHO como fonte de conteúdo. NÃO confie no
   COMENTÁRIO fornecido - ele foi escrito pela mesma IA que pode ter errado, e pode conter
   uma justificativa forçada para um gabarito incorreto.
2. Se a questão envolver cálculo (matemática, física, química, financeiro etc.), refaça a
   conta você mesmo, passo a passo, e só então compare com o GABARITO INFORMADO.
3. Se, ao resolver, você concluir que o GABARITO INFORMADO está errado (ou que nenhuma das
   alternativas está correta, ou que mais de uma está), marque "bate": false.
4. Confira TODOS os dados do enunciado, não só os que levam à resposta: se algum dado contradiz
   os outros (ex.: sistema com três condições em que a terceira não fecha com as duas primeiras,
   "progressão de números inteiros" com razão fracionária, valor que não confere com o resto),
   se falta informação para resolver, ou se o próprio COMENTÁRIO admite que os dados são
   inconsistentes, marque "bate": false - a questão está mal formulada mesmo que uma alternativa
   coincida com uma das contas possíveis.
5. Gere só um objeto JSON no formato de saída abaixo, sem texto fora do JSON.

FORMATO DE SAÍDA (JSON):
{
  "resolucao": "raciocínio/conta refeitos do zero, resumido, conferindo cada dado do enunciado",
  "gabarito_calculado": "sua resposta, no mesmo formato do GABARITO INFORMADO",
  "dados_consistentes": true ou false (false se QUALQUER dado do enunciado contradiz outro, se falta informação, ou se a sua própria resolução encontrou inconsistência),
  "bate": true ou false,
  "motivo": "curto, preenchido sempre que bate=false ou dados_consistentes=false"
}"""

USER_PROMPT_VERIFICAR_GABARITO = """TRECHO (fonte de verdade):
\"\"\"
{trecho}
\"\"\"

ENUNCIADO:
{enunciado}
{alternativas_bloco}
COMENTÁRIO GERADO (não confie cegamente, pode justificar um erro):
{comentario}

GABARITO INFORMADO: {gabarito}

Resolva a questão de novo do zero e confira se o gabarito informado está correto."""


def formatar_alternativas_bloco(questao: dict) -> str:
    alternativas = questao.get('alternativas')
    if not alternativas:
        return ''
    linhas = '\n'.join(f'{letra}) {texto}' for letra, texto in sorted(alternativas.items()))
    return f'\nALTERNATIVAS:\n{linhas}\n'


def verificar_gabarito(openai_client, model: str, trecho: str, questao: dict) -> tuple:
    """Segunda chamada independente, so pra mestre_questoes: resolve a questao do zero (sem
    confiar no comentario gerado, que pode estar errado) e confere se o gabarito bate. Achado
    real que motivou isso: um teste gerou um determinante calculado errado e a mesma IA forcou
    o gabarito pra uma alternativa que nao batia, inventando justificativa no comentario - so
    foi barrado por coincidencia (a citacao nao bateu), nao pela conta em si. Sem essa segunda
    chamada, uma questao assim ia pra fila de revisao humana parecendo correta."""
    gabarito = questao.get('gabarito') or questao.get('resposta')
    user_prompt = USER_PROMPT_VERIFICAR_GABARITO.format(
        trecho=trecho, enunciado=questao['enunciado'],
        alternativas_bloco=formatar_alternativas_bloco(questao),
        comentario=questao.get('comentario') or '', gabarito=gabarito,
    )
    resposta = openai_client.chat.completions.create(
        model=model,
        response_format={'type': 'json_object'},
        messages=[
            {'role': 'system', 'content': SYSTEM_PROMPT_VERIFICAR_GABARITO},
            {'role': 'user', 'content': user_prompt},
        ],
    )
    resultado = json.loads(resposta.choices[0].message.content)
    # achado 20/11: o verificador escreveu "as tres condicoes sao mutuamente inconsistentes" e mesmo
    # assim devolveu bate=true porque uma alternativa coincidia com duas das condicoes - a
    # consistencia dos dados virou pergunta separada e tambem reprova
    if resultado.get('dados_consistentes') is False:
        return False, 'dados do enunciado inconsistentes: ' + (resultado.get('motivo') or resultado.get('resolucao') or '')[:300]
    return bool(resultado.get('bate')), resultado.get('motivo') or ''


def embaralhar_alternativas(questao: dict) -> None:
    """Reordena as letras das alternativas DEPOIS de geradas, em vez de forcar o modelo a mirar
    numa letra especifica antes de gerar. Forcar a letra empurrava o modelo a as vezes inventar
    ou errar a conta pra fazer a resposta calculada bater com a letra pedida (achado real: um
    determinante calculado como 11 foi forcado a virar "9" so pra bater com a letra que a
    instrucao exigia). Embaralhar so a ordem, sem o modelo saber, corrige o vies de letra (sem
    isso a correta sai quase sempre na A) sem nenhum risco pro calculo - o CONTEUDO de cada
    alternativa nao muda, so o rotulo A-E."""
    alternativas = questao.get('alternativas')
    gabarito = questao.get('gabarito')
    if not alternativas or gabarito not in alternativas:
        return
    pares = list(alternativas.items())
    random.shuffle(pares)
    nova_alternativas = {}
    novo_gabarito = None
    mapa_letras = {}
    for nova_letra, (letra_original, texto) in zip('ABCDE', pares):
        nova_alternativas[nova_letra] = texto
        mapa_letras[letra_original] = nova_letra
        if letra_original == gabarito:
            novo_gabarito = nova_letra
    questao['alternativas'] = nova_alternativas
    questao['gabarito'] = novo_gabarito
    # o comentario (e a resolucao, se houver) foi escrito pelo modelo citando as letras
    # ORIGINAIS, antes do embaralhamento - sem isso, o texto podia terminar em "a alternativa A
    # esta correta" enquanto o campo gabarito (ja embaralhado) apontava outra letra (achado real:
    # 2 de 9 questoes de um lote de teste tinham exatamente essa contradicao).
    for campo in ('comentario', 'resolucao'):
        texto_campo = questao.get(campo)
        if texto_campo:
            questao[campo] = _remapear_letras_alternativas(texto_campo, mapa_letras)


# Referencia a letra de alternativa no comentario/resolucao. So letra MAIUSCULA: "item a item",
# "a alternativa a ser marcada" e "cada opção e compare" sao texto comum, nao referencia (o
# padrao antigo aceitava minuscula e corrompia essas frases). Tres formas, numa passada so:
#  1) palavra-chave + lista: "alternativa C", "as alternativas A e B", "letra D", "gabarito: E",
#     "a resposta correta é a C" (o padrao antigo so via o singular sem lista);
#  2) rotulo no inicio da linha ou depois de pontuacao: "A) Incorreta. ... B) Correta." - o estilo
#     mais comum de comentario de banca, que ficava com as letras antigas (achado real 10/11:
#     comentario explicando "A) falsificacao de documento particular" com a A sendo "fato atipico");
#  3) letra entre parenteses: "(B) afirmar que...".
_PADRAO_REFERENCIA_LETRA = re.compile(
    r'(?P<kw>(?i:\b(?:alternativas?|letras?|op[cç](?:[aã]o|[oõ]es)|itens?|assertivas?|gabarito|'
    r'resposta)\b(?:\s+(?:correta|certa|incorreta|errada|adequada|verdadeira|falsa)s?)?)'
    r'\s*(?::|=|(?:é|seria|são)(?:\s+(?:a|as|o))?)?\s*)'
    r'(?P<lista>[A-E](?:\s*(?:,|\be\b|\bou\b)\s*[A-E])*)(?![A-Za-zÀ-ú])'
    r'|(?P<rot>(?m:^)[ \t]*(?:[-•*][ \t]*)?\(?|(?<=[.;:!?])[ \t]+\(?)(?P<letra>[A-E])(?=\)|:[ \t]|[ \t][-–—][ \t])'
    r'|(?P<par>\()(?P<letra2>[A-E])(?=\))'
)


# Depois de remapear, o comentario nao pode apontar outra letra como correta (se apontar, o
# remapeamento nao pegou alguma forma de escrever e o card ficaria contraditorio).
_PADRAO_LETRA_CORRETA = re.compile(
    r'(?i:\b(?:alternativa|resposta|op[cç][aã]o|letra)\s+(?:correta|certa)\s+(?:é|seria)\s+(?:a\s+)?)([A-E])(?![A-Za-zÀ-ú])'
    r'|(?i:\b(?:alternativa|letra|resposta\s+correta\s+é\s+a)\b)\s*:?\s*([A-E])(?![A-Za-zÀ-ú])'
    r'(?=[^.\n]{0,30}\b(?i:é\s+a\s+correta|está\s+correta|correta\b|gabarito))'
    r'|(?i:\bgabarito\b)\s*:?\s*(?:é\s+(?:a\s+)?)?(?:letra\s+|alternativa\s+)?([A-E])(?![A-Za-zÀ-ú])'
)
_PADRAO_ROTULO_CORRETA = re.compile(
    r'(?:(?m:^)[ \t]*(?:[-•*][ \t]*)?|(?<=[.;:!?])[ \t]+)\(?([A-E])(?:\)|:|[ \t][-–—])\s*(?i:correta|certa)\b'
)
# "assinale a INCORRETA/EXCETO": ai "A) Correta." quer dizer que a afirmacao A e verdadeira, ou
# seja NAO e a resposta - rotulo so serve de indicio quando a questao pede a correta
_PEDE_INCORRETA = re.compile(r'(?i)\b(?:incorret|errad|exceto|falsa|não\s+(?:é|está|corresponde|se\s+aplica))')


def problemas_questao_curada(r: dict) -> list:
    """O que impede uma questao de material oficial de ir direto pro simulado (fica pendente pra
    alguem olhar): alternativa que era imagem no PDF (vazia), alternativas faltando/repetidas,
    comentario vazio (era imagem) ou comentario que aponta outra letra como correta (erro do
    proprio material - achado real: 'A) Correta ... Gabarito: B' no PDF do MPSP)."""
    problemas = []
    if r.get('formato') == 'abcde':
        alternativas = r.get('alternativas') or {}
        if sorted(alternativas) not in (list('ABCDE'), list('ABCD')):
            problemas.append('alternativas incompletas')
        valores = [re.sub(r'\s+', ' ', (v or '').strip().lower()) for v in alternativas.values()]
        if any(not v for v in valores):
            problemas.append('alternativa vazia')
        elif len(set(valores)) < len(valores):
            problemas.append('alternativas repetidas')
        if letra_contradiz_gabarito(r):
            problemas.append('comentario contradiz gabarito')
    if not (r.get('comentario') or '').strip():
        problemas.append('comentario vazio')
    return problemas


def letra_contradiz_gabarito(questao: dict) -> str:
    """Letra que o comentario aponta como correta e nao e o gabarito, ou ''."""
    gabarito = questao.get('gabarito')
    pede_incorreta = bool(_PEDE_INCORRETA.search(questao.get('enunciado') or ''))
    for campo in ('comentario', 'resolucao'):
        texto = questao.get(campo) or ''
        if not pede_incorreta:
            for m in _PADRAO_LETRA_CORRETA.finditer(texto):
                letra = next(g for g in m.groups() if g)
                if letra != gabarito:
                    return letra
            rotulos = {m.group(1) for m in _PADRAO_ROTULO_CORRETA.finditer(texto)}
            if len(rotulos) == 1 and gabarito not in rotulos:
                return rotulos.pop()
        else:
            for m in re.finditer(r'(?i:\bgabarito\b)\s*:?\s*(?:é\s+(?:a\s+)?)?(?:letra\s+|alternativa\s+)?([A-E])(?![A-Za-zÀ-ú])', texto):
                if m.group(1) != gabarito:
                    return m.group(1)
    return ''


def _remapear_letras_alternativas(texto: str, mapa_letras: dict) -> str:
    def trocar(letra):
        return mapa_letras.get(letra, letra)

    def substituir(m):
        if m.group('kw') is not None:
            lista = re.sub(r'[A-E]', lambda x: trocar(x.group(0)), m.group('lista'))
            return m.group('kw') + lista
        if m.group('rot') is not None:
            return m.group('rot') + trocar(m.group('letra'))
        return m.group('par') + trocar(m.group('letra2'))
    return _PADRAO_REFERENCIA_LETRA.sub(substituir, texto)


class MaterialNaoEncontrado(Exception):
    pass


class ProdutoInvalido(Exception):
    pass


class EstoqueInsuficiente(Exception):
    pass


class QuestaoNaoEncontrada(Exception):
    pass


class DecisaoInvalida(Exception):
    pass


def get_supabase():
    return create_client(os.environ['SUPABASE_URL'], os.environ['SUPABASE_KEY'])


def get_openai():
    return OpenAI(api_key=os.environ['OPENAI_API_KEY'])


def buscar_exemplo_calibracao(supabase, concurso: str, materia: str, formato: str) -> str:
    """Busca 1 questao real (origem='banco_real', ja revisada por humano no curso de
    origem) da mesma materia/formato pra calibrar tom e profundidade do comentario
    gerado pela IA. Best-effort: se nao achar nenhuma, retorna bloco vazio - a
    geracao segue normalmente sem calibracao, so com o TRECHO como fonte."""
    if not formato:
        return ''
    consulta = (
        supabase.table('questoes')
        .select('enunciado, gabarito, comentario')
        .eq('origem', 'banco_real')
        .eq('status', 'aprovada')
        .eq('materia', materia)
        .eq('formato', formato)
    )
    if concurso:
        consulta = consulta.eq('concurso', resolver_concurso(concurso))
    resultado = consulta.limit(1).execute()
    if not resultado.data:
        return ''
    exemplo = resultado.data[0]
    return BLOCO_EXEMPLO_CALIBRACAO.format(**exemplo)


def buscar_enunciados_existentes(supabase, registro: dict, produto: str, limite: int = 8) -> str:
    """Enunciados ja gerados pra esse mesmo tema (inclui os do lote em andamento, que ja foram
    gravados) pra o modelo variar o angulo - sem isso, pedir N questoes do mesmo tema manda
    o mesmo trecho N vezes e a tendencia e sair N questoes sobre o mesmo ponto."""
    resultado = (
        supabase.table('questoes')
        .select('enunciado')
        .eq('concurso', registro['concurso'])
        .eq('materia', registro['materia'])
        .eq('tema', registro['tema'])
        .eq('origem', produto)
        .order('id', desc=True)
        .limit(limite)
        .execute()
    )
    if not resultado.data:
        return ''
    lista = '\n'.join(f"- {r['enunciado'][:300]}" for r in resultado.data)
    return BLOCO_EVITAR_REPETICAO.format(lista=lista)


def formatar_instrucoes_extra(instrucoes: str) -> str:
    """Bloco de instrucao livre digitada pelo usuario no chat (ex.: 'que envolvam calculo com
    matrizes', 'nivel dificil', 'estilo Cesgranrio') - sem isso, qualquer pedido que nao seja
    concurso/materia/formato se perdia ao virar chamada de gerar_questoes, porque a ferramenta
    so aceitava esses campos fixos."""
    if not instrucoes:
        return ''
    return BLOCO_INSTRUCOES_EXTRA.format(instrucoes=instrucoes.strip())


# so expressoes que nao tem uso legitimo numa questao - "no trecho do texto" e normal em
# questao de Portugues, entao "trecho" sozinho nao entra
REFERENCIA_FONTE_INTERNA = re.compile(
    r'\b(?:trecho|texto) (?:fornecido|apresentado|transcrito)\b|\bo trecho (?:informa|indica|descreve)\b'
    r'|\b(?:descrit[oa]|mencionad[oa]|citad[oa]) no (?:trecho|coment[aá]rio)\b'
    r'|\bo coment[aá]rio (?:apresentado|citado|normativo)\b|\bconforme o coment[aá]rio\b'
    r'|\b(?:artigo|dispositivo) (?:indicado|mencionado|citado|em coment[oa])\b',
    re.IGNORECASE,
)


# questao Certo/Errado nao tem alternativa - se falar nelas, copiou o comentario de uma questao
# pronta de multipla escolha usada como fonte (achado real: "Verificando o erro das outras
# alternativas: A) Não, se trata do crime previsto no art. 303"). "condutas alternativas" e uso
# legitimo, por isso nao basta a palavra solta.
REFERENCIA_ALTERNATIVAS = re.compile(
    r'\boutras alternativas\b|\balternativa\s+[A-E]\b|\b[A-E]\)\s+(?:N[ãa]o|Errad|Incorret|Corret)'
    r'|\ba alternativa (?:erra|est[aá]|[ée] (?:incorreta|correta|errada|certa))\b',
    re.IGNORECASE,
)


# "o texto" como fonte: em Portugues/Ingles/Redacao "o texto afirma" e o texto de apoio da
# questao (uso legitimo), entao so vale nas outras materias. Achado real (06/11, Direito Penal):
# "O texto deixa claro que...", "Conforme a classificação apresentada".
REFERENCIA_TEXTO_FONTE = re.compile(
    r'\bo texto (?:deixa claro|[ée] expresso|afirma|informa|traz|menciona|apresenta|esclarece|destaca)\b'
    r'|\b(?:conforme|segundo|de acordo com) o (?:texto|trecho)\b|\bclassifica[cç][aã]o apresentada\b'
    # achado 20/11: "O enunciado descreve exatamente a mesma PA do exercício em que..."
    r'|\bmesm[ao]\b[^.]{0,60}\bdo exerc[ií]cio\b|\bdo exerc[ií]cio (?:original|anterior|base|de refer[eê]ncia)\b'
    # "crime material" e termo tecnico; so "no material"/"conforme o material" denunciam a fonte
    r'|\bno material\b|\b(?:conforme|segundo|de acordo com) o material\b'
    r'|\bo material (?:traz|afirma|apresenta|informa|destaca|menciona|descreve|define|explica|chama)\b'
    r'|\b(?:como|que) o material\b',
    re.IGNORECASE,
)
MATERIAS_COM_TEXTO_DE_APOIO = ('portugues', 'ingles', 'redacao', 'lingua')


FORMATO_PADRAO_CONCURSO = {'INSS': 'certo_errado'}

PROMPT_REESCREVER_SEM_FONTE = """Você revisa a redação de uma questão de concurso que vai direto para o aluno.
O aluno NÃO vê o material de onde a questão saiu, então o texto não pode se referir a ele
("o texto destaca", "o material afirma", "segundo o texto", "conforme o trecho", "a mesma ... do
exercício", "a alternativa" numa questão Certo/Errado etc.). Reescreva SÓ essas passagens, atribuindo
a informação à lei, à norma, à doutrina ou ao conceito (ex.: "Segundo o art. 5º da CF", "Por
definição"). NÃO mude gabarito, alternativas, números, nem o conteúdo de nenhum trecho entre aspas.
Devolva o mesmo objeto JSON, com as mesmas chaves."""


def reescrever_sem_fonte(openai_client, model: str, questao: dict) -> dict:
    """Uma chamada que só corrige a redação; se a resposta mexer em gabarito/alternativas ou vier
    quebrada, fica a versão original (que então é rejeitada como antes)."""
    try:
        resposta = openai_client.chat.completions.create(
            model=model,
            response_format={'type': 'json_object'},
            messages=[
                {'role': 'system', 'content': PROMPT_REESCREVER_SEM_FONTE},
                {'role': 'user', 'content': json.dumps(questao, ensure_ascii=False)},
            ],
        )
        nova = json.loads(resposta.choices[0].message.content)
    except Exception:  # noqa: BLE001
        return questao
    if nova.get('gabarito') != questao.get('gabarito') or nova.get('alternativas') != questao.get('alternativas'):
        return questao
    if not (nova.get('enunciado') or '').strip():
        return questao
    return {**questao, **{k: nova[k] for k in ('enunciado', 'comentario', 'resposta', 'resolucao') if k in nova and nova[k]}}


def cita_fonte_interna(questao: dict, formato: str = None, materia: str = None) -> str:
    """Primeira expressao que denuncia a fonte interna (o aluno nao ve o TRECHO), ou ''."""
    partes = [questao.get('enunciado'), questao.get('comentario'), questao.get('resposta')]
    partes += list((questao.get('alternativas') or {}).values())
    texto = ' '.join(p for p in partes if p)
    m = REFERENCIA_FONTE_INTERNA.search(texto)
    if not m and formato == 'certo_errado':
        m = REFERENCIA_ALTERNATIVAS.search(texto)
    if not m and materia and not _normalizar_texto(materia).startswith(MATERIAS_COM_TEXTO_DE_APOIO):
        m = REFERENCIA_TEXTO_FONTE.search(texto)
    return m.group(0) if m else ''


def gerar_questao(
    materia: str, tema: str, produto: str = 'mestre_questoes', model: str = 'gpt-5.1',
    concurso: str = None, formato: str = None, instrucoes: str = None,
) -> dict:
    if produto not in PRODUTOS:
        raise ProdutoInvalido(f'produto deve ser um de {list(PRODUTOS)}, recebido {produto!r}')
    produto_config = PRODUTOS[produto]
    if not formato and produto == 'mestre_questoes':
        # achado 18/12 (Milene): "15 questões para o Banco do Brasil" saiu Certo/Errado - o padrão
        # era fixo. O formato padrão é o da banca do concurso (só o INSS/CESPE é Certo/Errado)
        formato = FORMATO_PADRAO_CONCURSO.get(resolver_concurso(concurso or ''), 'abcde')
    formato_resolvido = formato or produto_config['formato_padrao']
    if formato_resolvido not in produto_config['formatos']:
        raise ProdutoInvalido(
            f"formato deve ser um de {list(produto_config['formatos'])} pra produto={produto!r}, "
            f'recebido {formato_resolvido!r}'
        )
    config = produto_config['formatos'][formato_resolvido]
    exigir_citacao = produto_config['exigir_citacao']

    supabase = get_supabase()
    openai_client = get_openai()

    materia = canonizar_materia(materia)
    consulta_fonte = supabase.table('material_fonte').select('*').eq('materia', materia).eq('tema', tema)
    if concurso:
        consulta_fonte = consulta_fonte.eq('concurso', resolver_concurso(concurso))
    fonte = consulta_fonte.limit(1).execute()
    if fonte.data and len((fonte.data[0].get('trecho') or '').strip()) < TRECHO_MINIMO:
        # sobra do parser de apostila (achado real: "Pronome" com 10 caracteres, "MEDIDAS DE"
        # com 10) - sem conteudo nenhum o modelo inventa tudo
        raise MaterialNaoEncontrado(f'trecho de material_fonte curto demais para materia={materia!r} tema={tema!r}')
    if fonte.data:
        registro = fonte.data[0]
        trecho = registro['trecho']
    else:
        # sem apostila cadastrada pra essa materia/tema (ex.: Direito Penal do TJSP, que so
        # tem banco de questoes prontas) - cai pro banco_real como fonte, usando so o
        # comentario como "trecho": e onde fica a citacao literal de lei. Mandar tambem
        # enunciado/gabarito rotulados fazia o modelo escrever "o comentario"/"o enredo
        # descreve que Joana..." no texto que vai pro aluno. Sorteia entre as candidatas pra nao
        # gerar sempre em cima da mesma questao quando ha varias da mesma materia/tema. So
        # aprovada: banco_real importado com parser antigo teve comentario trocado entre
        # questoes, e pendente/rejeitada pode ser justamente uma dessas.
        consulta_real = (
            supabase.table('questoes').select('*')
            .eq('origem', 'banco_real').eq('status', 'aprovada').eq('materia', materia).eq('tema', tema)
        )
        if concurso:
            consulta_real = consulta_real.eq('concurso', resolver_concurso(concurso))
        reais = [r for r in consulta_real.execute().data if r.get('comentario')]
        if not reais:
            raise MaterialNaoEncontrado(
                f'nenhum material_fonte nem questao banco_real para materia={materia!r} tema={tema!r}'
            )
        registro_real = random.choice(reais)
        registro = {
            'concurso': registro_real['concurso'], 'materia': registro_real['materia'],
            'tema': registro_real['tema'], 'arquivo_origem': registro_real['arquivo_origem'],
        }
        trecho = registro_real['comentario']

    exemplo_calibracao = buscar_exemplo_calibracao(supabase, registro['concurso'], registro['materia'], formato_resolvido)

    user_prompt = config['user_prompt'].format(
        concurso=registro['concurso'], materia=registro['materia'],
        tema=registro['tema'], trecho=trecho, exemplo_calibracao=exemplo_calibracao,
        evitar=buscar_enunciados_existentes(supabase, registro, produto),
        instrucoes=formatar_instrucoes_extra(instrucoes),
    )
    if formato_resolvido == 'certo_errado':
        # mesmo vies do abcde: sem sorteio o modelo tende a montar so "pegadinha" (gabarito ERRADO)
        user_prompt += f'\nO gabarito desta questão DEVE ser {random.choice(["CERTO", "ERRADO"])}.'

    # o prompt proibe, mas o modelo ainda escapa "o crime descrito no trecho" de vez em quando -
    # gera de novo uma vez antes de desistir
    for _ in range(2):
        resposta = openai_client.chat.completions.create(
            model=model,
            response_format={'type': 'json_object'},
            messages=[
                {'role': 'system', 'content': config['system_prompt']},
                {'role': 'user', 'content': user_prompt},
            ],
        )
        questao = json.loads(resposta.choices[0].message.content)
        cita_fonte = cita_fonte_interna(questao, formato_resolvido, registro['materia'])
        if not cita_fonte:
            break
    if cita_fonte:
        # achado 18/12: 2 de 15 questões boas descartadas só por "o texto destaca" no comentário.
        # Em vez de jogar fora, reescreve a redação sem mexer em gabarito/alternativas/citações
        questao = reescrever_sem_fonte(openai_client, model, questao)
        cita_fonte = cita_fonte_interna(questao, formato_resolvido, registro['materia'])
    if formato_resolvido == 'abcde':
        embaralhar_alternativas(questao)

    # pergunta com calculo (tem "resolucao" preenchida) nao precisa de citacao - a exigencia de
    # citacao existe pra barrar lei/artigo inventado, nao faz sentido pra formula de matematica
    # generica (achado real: questao de determinante 2x2 com conta certa foi rejeitada so por
    # nao ter citado nada). Se o modelo citar mesmo assim, a citacao ainda precisa ser literal.
    tem_calculo = bool(questao.get('resolucao'))
    texto_para_validar = questao.get('comentario') or questao.get('resposta', '')
    citacao_ok = validar_citacao(texto_para_validar, trecho, exigir_citacao and not tem_calculo)

    gabarito_ok, motivo_gabarito = True, ''
    if produto == 'mestre_questoes' and (citacao_ok or tem_calculo):
        # verifica gabarito quando a citacao ja passou (fluxo normal) OU quando tem calculo
        # (mesmo se a citacao falhar, queremos saber se a conta bate - e o motivo mais util
        # pra mostrar no card de revisao). So pra mestre_questoes: revisao_farol e resposta
        # livre, sem "certo/errado" pra recalcular.
        gabarito_ok, motivo_gabarito = verificar_gabarito(openai_client, model, trecho, questao)

    if tem_calculo and not gabarito_ok:
        status = 'rejeitada'
        motivo_rejeicao = f'verificacao independente do gabarito nao bateu: {motivo_gabarito}'
    elif not citacao_ok:
        status = 'rejeitada'
        motivo_rejeicao = 'citacao legal nao encontrada literalmente no material_fonte'
    elif not gabarito_ok:
        status = 'rejeitada'
        motivo_rejeicao = f'verificacao independente do gabarito nao bateu: {motivo_gabarito}'
    elif cita_fonte:
        status = 'rejeitada'
        motivo_rejeicao = f'texto se refere a fonte interna em vez de ser autonomo: {cita_fonte!r}'
    elif formato_resolvido == 'abcde' and letra_contradiz_gabarito(questao):
        status = 'rejeitada'
        motivo_rejeicao = (
            f"comentario aponta a alternativa {letra_contradiz_gabarito(questao)} como correta, "
            f"mas o gabarito e {questao.get('gabarito')}"
        )
    else:
        status = 'pendente_revisao'
        motivo_rejeicao = None

    hash_conteudo = hashlib.sha256(questao['enunciado'].encode('utf-8')).hexdigest()

    insercao = {
        'concurso': registro['concurso'],
        'materia': registro['materia'],
        'tema': registro['tema'],
        'origem': produto,
        'formato': formato_resolvido,
        'status': status,
        'motivo_rejeicao': motivo_rejeicao,
        'enunciado': questao['enunciado'],
        'alternativas': questao.get('alternativas'),
        'gabarito': questao.get('gabarito') or questao.get('resposta'),
        'comentario': questao.get('comentario'),
        'arquivo_origem': registro['arquivo_origem'],
        'hash_conteudo': hash_conteudo,
    }
    resultado = supabase.table('questoes').insert(insercao).execute()

    return {
        'id': resultado.data[0]['id'],
        'status': status,
        'citacao_validada': citacao_ok,
        'gabarito_validado': gabarito_ok,
        'motivo_rejeicao': motivo_rejeicao,
        **questao,
    }


def listar_temas(concurso: str) -> list[tuple]:
    """Materia/tema distintos usados como fonte de geracao do concurso: prioriza material_fonte
    (apostila/teoria, mantem a ordem do sumario), com fallback pra questoes de banco_real quando
    a materia/tema nao tem apostila cadastrada (ex.: Direito Penal do TJSP, que so tem banco de
    questoes prontas - ver fallback espelhado em gerar_questao)."""
    supabase = get_supabase()
    linhas_fonte = _buscar_todas(
        supabase.table('material_fonte')
        .select('materia, tema, ordem')
        .eq('concurso', resolver_concurso(concurso))
        .order('materia')
        .order('ordem')
        .order('id')
    )

    vistos = set()
    temas = []
    for linha in linhas_fonte:
        chave = (linha['materia'], linha['tema'])
        if chave not in vistos:
            vistos.add(chave)
            temas.append(chave)

    linhas_real = _buscar_todas(
        supabase.table('questoes')
        .select('materia, tema')
        .eq('origem', 'banco_real')
        .eq('status', 'aprovada')
        .eq('concurso', resolver_concurso(concurso))
        .order('id')
    )
    materias_apostila = {m for m, _ in temas}
    for linha in linhas_real:
        chave = (linha['materia'], linha.get('tema'))
        if _materia_tem_apostila(linha['materia'], materias_apostila):
            continue
        if chave[1] and chave not in vistos:
            vistos.add(chave)
            temas.append(chave)

    if not temas:
        raise MaterialNaoEncontrado(f'nenhum material_fonte nem questoes banco_real para concurso={concurso!r}')
    return temas


def listar_materias_geracao(concurso: str) -> list:
    """Nomes de materia distintos disponiveis como fonte de geracao via IA do concurso -
    material_fonte (apostila/teoria), com fallback pra questoes de banco_real quando a materia
    so tem banco de questoes prontas cadastrado, sem apostila (ver mesmo fallback em
    listar_temas/gerar_questao). Diferente de listar_materias, que e sourced de questoes ja
    aprovadas (usado pra simulado). Usado pelo assistente quando o pedido de geracao menciona
    uma materia/bloco especifico, pra descobrir o nome exato salvo no banco (ex.: usuario pede
    'Bloco I', o nome real e 'Op Bloco I')."""
    supabase = get_supabase()
    linhas_fonte = _buscar_todas(
        supabase.table('material_fonte')
        .select('materia')
        .eq('concurso', resolver_concurso(concurso))
        .order('id')
    )
    materias = {linha['materia'] for linha in linhas_fonte}

    linhas_real = _buscar_todas(
        supabase.table('questoes')
        .select('materia')
        .eq('origem', 'banco_real')
        .eq('status', 'aprovada')
        .eq('concurso', resolver_concurso(concurso))
        .order('id')
    )
    materias_apostila = set(materias)
    materias |= {
        linha['materia'] for linha in linhas_real
        if not _materia_tem_apostila(linha['materia'], materias_apostila)
    }

    return sorted(materias)


def gerar_lote(
    concurso: str, quantidade: int, produto: str = 'mestre_questoes', model: str = 'gpt-5.1',
    formato: str = None, materia: str = None, instrucoes: str = None,
) -> dict:
    """Gera `quantidade` questoes novas via IA, uma por tema em round-robin. Nunca reaproveita -
    Mestre em Questoes e sempre 100% gerado. Falhas pontuais (ex.: duplicata de hash) nao derrubam
    o lote inteiro, ficam listadas em 'falhas'. formato (opcional, so vale pra mestre_questoes):
    'certo_errado' (padrao) ou 'abcde'. materia (opcional) restringe a geracao a uma materia OU a
    um tema especifico dentro dela (ex.: 'Bloco I' bate qualquer tema de 'Op Bloco I', mas
    'Matrizes e Determinantes' bate so o tema exato) - sem isso, um pedido de tema especifico podia
    sair com qualquer assunto da materia inteira (bug real: pedido de 'Matrizes e Determinantes'
    saia com Conjuntos, Sistemas de Equacao etc., porque so existia filtro por materia). tema e
    materia vem sempre do Sumario das Apostilas Esquematizadas (unica fonte de material_fonte,
    listar_temas ja usa so essa tabela), nunca de outro material de referencia. Casamento e por
    token normalizado (case/acento/numeral-insensitive), nao substring crua."""
    temas = listar_temas(concurso)

    if materia:
        materia_norm = _normalizar_texto(canonizar_materia(materia))
        temas_filtrados = [
            (m, t) for m, t in temas
            if _materia_bate(materia_norm, _normalizar_texto(m)) or _materia_bate(materia_norm, _normalizar_texto(t))
        ]
        if not temas_filtrados:
            raise MaterialNaoEncontrado(
                f'nenhuma materia/tema do material_fonte de concurso={concurso!r} bate com materia={materia!r}'
            )
        temas = temas_filtrados

    # ordem aleatoria dos temas: sem isso "gere 10 do INSS" saia todo da 1a materia em ordem
    # alfabetica e repetir o pedido caia sempre nos mesmos temas
    temas = list(temas)
    random.shuffle(temas)
    resultados = []
    falhas = []
    sem_material = set()
    tentativas = 0
    for materia, tema in itertools.cycle(temas):
        if len(resultados) + len(falhas) >= quantidade or tentativas >= quantidade + len(temas):
            break
        if len(sem_material) == len(temas):
            break
        if (materia, tema) in sem_material:
            continue
        tentativas += 1
        try:
            resultados.append(gerar_questao(
                materia, tema, produto, model, concurso=concurso, formato=formato, instrucoes=instrucoes,
            ))
        except MaterialNaoEncontrado:
            # tema sem conteudo utilizavel: pula pro proximo em vez de gastar a vaga do lote
            sem_material.add((materia, tema))
        except Exception as e:
            falhas.append({'materia': materia, 'tema': tema, 'erro': str(e)})
    if not resultados and not falhas and sem_material:
        falhas.append({'materia': materia, 'tema': None, 'erro': 'nenhum tema com conteudo utilizavel'})

    return {
        'concurso': concurso,
        'produto': produto,
        'solicitado': quantidade,
        'gerado_com_sucesso': len(resultados),
        'pendente_revisao': sum(1 for r in resultados if r['status'] == 'pendente_revisao'),
        'rejeitada': sum(1 for r in resultados if r['status'] == 'rejeitada'),
        'falhas': falhas,
        'questoes': resultados,
    }


DECISOES_VALIDAS = ('aprovada', 'rejeitada')


def revisar_questao(questao_id: int, decisao: str, revisado_por: str = None, motivo_rejeicao: str = None) -> dict:
    """Aplica a decisao de revisao humana numa questao pendente (ou ja revisada -
    pode-se corrigir uma decisao anterior). Nenhuma questao vira 'aprovada' por
    nenhum outro caminho que nao seja este, conforme regra de negocio do briefing."""
    if decisao not in DECISOES_VALIDAS:
        raise DecisaoInvalida(f'decisao deve ser uma de {DECISOES_VALIDAS}, recebido {decisao!r}')

    supabase = get_supabase()
    atualizacao = {
        'status': decisao,
        'revisado_por': revisado_por,
        'revisado_em': datetime.now(timezone.utc).isoformat(),
        'motivo_rejeicao': motivo_rejeicao if decisao == 'rejeitada' else None,
    }
    resultado = supabase.table('questoes').update(atualizacao).eq('id', questao_id).execute()
    if not resultado.data:
        raise QuestaoNaoEncontrada(f'nenhuma questao com id={questao_id!r}')
    return resultado.data[0]


def _prioridade_reuso(questao: dict):
    usos = questao.get('usada_em') or []
    return (len(usos), max(usos) if usos else '')


def _candidatas_aprovadas(supabase, concurso: str, materia: str = None, formato: str = None) -> list:
    # revisao_farol e flashcard (pergunta + resposta livre, sem alternativas): aprovado no chat,
    # entrava no simulado como se fosse questao
    consulta = (
        supabase.table('questoes').select('*').eq('concurso', resolver_concurso(concurso))
        .eq('status', 'aprovada').neq('origem', 'revisao_farol')
    )
    if materia:
        # canonizar resolve abreviacao/apelido ("RLM", "Dir Penal", "Língua Portuguesa"); ilike
        # sem coringa cobre o resto (so maiuscula/minuscula diferente)
        consulta = consulta.ilike('materia', canonizar_materia(materia))
    if formato:
        consulta = consulta.eq('formato', formato)
    candidatas = _buscar_todas(consulta.order('id'))
    # sorteio de verdade: embaralha antes e o sort estavel so separa por uso. Sem isso "simulado
    # de 20" pegava as 20 nunca usadas de menor id - questoes seguidas do mesmo arquivo/tema
    random.shuffle(candidatas)
    candidatas.sort(key=_prioridade_reuso)
    return candidatas


def listar_concursos() -> list:
    """Siglas de concurso com material_fonte cadastrado (habilitadas pra geracao via IA),
    na grafia exata salva no banco - usado pelo assistente antes de gerar_questoes quando o
    usuario menciona o concurso pelo nome por extenso (ex.: 'Banco do Brasil', 'Petrobrás')
    em vez da sigla interna ('BB', 'PETR'), que e o que fica salvo no banco."""
    supabase = get_supabase()
    linhas = _buscar_todas(supabase.table('material_fonte').select('concurso').order('id'))
    return sorted({linha['concurso'] for linha in linhas})


def listar_materias(concurso: str) -> list:
    """Nomes de materia distintos com estoque aprovado para o concurso, na grafia exata
    salva no banco - usado pelo assistente pra alinhar a distribuicao por materia de um
    simulado antes de chamar sortear_simulado_estratificado (nomes tipo 'RLM' nao sao
    obvios a partir do pedido em linguagem natural do usuario)."""
    supabase = get_supabase()
    linhas = _buscar_todas(
        supabase.table('questoes')
        .select('materia')
        .eq('concurso', resolver_concurso(concurso))
        .eq('status', 'aprovada')
        .order('id')
    )
    return sorted({linha['materia'] for linha in linhas})


def _marcar_usadas(supabase, selecionadas: list) -> None:
    agora = datetime.now(timezone.utc).isoformat()
    for questao in selecionadas:
        novo_usada_em = (questao.get('usada_em') or []) + [agora]
        supabase.table('questoes').update({'usada_em': novo_usada_em}).eq('id', questao['id']).execute()


def sortear_simulado(concurso: str, quantidade: int, formato: str = None) -> dict:
    """Monta um simulado sorteando questoes JA aprovadas do banco. Sem IA - se nao houver
    estoque aprovado suficiente, falha (nao existe fallback gerando questoes novas para
    simulado, e regra de negocio). Prioriza questoes nunca usadas ou usadas ha mais tempo.
    formato (opcional) restringe a 'certo_errado' ou 'abcde' - sem isso o sorteio mistura os
    dois formatos aprovados pra mesma materia, o que nao e o que o usuario pede na pratica
    quando fala em "modelo Certo/Errado" ou "multipla escolha"."""
    supabase = get_supabase()

    candidatas = _candidatas_aprovadas(supabase, concurso, formato=formato)
    if len(candidatas) < quantidade:
        raise EstoqueInsuficiente(
            f'apenas {len(candidatas)} questoes aprovadas para concurso={concurso!r} '
            f'formato={formato!r} (pedido de {quantidade}) - simulado nunca usa IA, so '
            f'reaproveitamento do banco'
        )

    selecionadas = candidatas[:quantidade]
    _marcar_usadas(supabase, selecionadas)

    return {
        'concurso': concurso,
        'quantidade': len(selecionadas),
        'questoes': selecionadas,
    }


def sortear_simulado_estratificado(concurso: str, distribuicao: dict, formato: str = None) -> dict:
    """Igual sortear_simulado, mas com quantidade fixa por materia (ex.: {'Português': 3,
    'Redação Oficial': 1, ...}), pra atender pedidos de simulado com proporcao definida por
    materia em vez de so um total solto. Confere o estoque de TODAS as materias pedidas antes
    de marcar qualquer questao como usada - ou monta o simulado inteiro, ou nao mexe em nada
    (evita gastar estoque de materias que tinham saldo enquanto outra materia falha). formato
    (opcional) restringe a 'certo_errado' ou 'abcde', aplicado igual em todas as materias."""
    supabase = get_supabase()

    # "Português" e "Língua Portuguesa" na mesma distribuicao sorteavam as mesmas questoes duas vezes
    somada = {}
    for materia, quantidade in distribuicao.items():
        chave = canonizar_materia(materia)
        somada[chave] = somada.get(chave, 0) + int(quantidade)
    distribuicao = somada

    candidatas_por_materia = {}
    faltando = []
    for materia, quantidade in distribuicao.items():
        candidatas = _candidatas_aprovadas(supabase, concurso, materia, formato=formato)
        if len(candidatas) < quantidade:
            faltando.append({'materia': materia, 'pedido': quantidade, 'disponivel': len(candidatas)})
        candidatas_por_materia[materia] = candidatas

    if faltando:
        detalhe = '; '.join(f"{f['materia']}: pedido {f['pedido']}, disponivel {f['disponivel']}" for f in faltando)
        raise EstoqueInsuficiente(
            f'estoque aprovado insuficiente para concurso={concurso!r} formato={formato!r} '
            f'nas materias: {detalhe} - simulado nunca usa IA, so reaproveitamento do banco'
        )

    selecionadas = []
    for materia, quantidade in distribuicao.items():
        selecionadas.extend(candidatas_por_materia[materia][:quantidade])

    _marcar_usadas(supabase, selecionadas)

    return {
        'concurso': concurso,
        'distribuicao': distribuicao,
        'quantidade': len(selecionadas),
        'questoes': selecionadas,
    }


# =====================================================================
# Administracao de conteudo (pagina /material) - lista/inclui/exclui
# material_fonte (apostilas, usado pra gerar por IA) e questoes curadas
# (banco_real/simulado_migrado, importadas prontas - nunca gerado por IA).
# So reaproveita os parsers/regras de status que ja existiam via script,
# nao inventa fluxo novo.
# =====================================================================

# 500 estourou statement timeout do Supabase com questoes longas (comentario + alternativas)
LOTE_UPSERT = 100


def listar_material_fonte(concurso: str = None, materia: str = None) -> list:
    supabase = get_supabase()
    consulta = supabase.table('material_fonte').select('*')
    if concurso:
        consulta = consulta.eq('concurso', resolver_concurso(concurso))
    if materia:
        consulta = consulta.ilike('materia', canonizar_materia(materia))
    linhas = _buscar_todas(consulta.order('id'))
    resultado = []
    for linha in linhas:
        linha = dict(linha)
        linha['tamanho_trecho'] = len(linha.pop('trecho', '') or '')
        resultado.append(linha)
    resultado.sort(key=lambda x: (x['concurso'], x['materia'], x.get('ordem') or 0))
    return resultado


def buscar_material_fonte(id: int) -> dict:
    supabase = get_supabase()
    resultado = supabase.table('material_fonte').select('*').eq('id', id).limit(1).execute()
    if not resultado.data:
        raise QuestaoNaoEncontrada(f'nenhum material_fonte com id={id!r}')
    return resultado.data[0]


def excluir_material_fonte(ids: list) -> list:
    if not ids:
        return []
    supabase = get_supabase()
    apagadas = []
    for i in range(0, len(ids), 200):
        apagadas += supabase.table('material_fonte').select('*').in_('id', ids[i:i + 200]).execute().data
    ids_validos = [linha['id'] for linha in apagadas]
    for i in range(0, len(ids_validos), 200):
        supabase.table('material_fonte').delete().in_('id', ids_validos[i:i + 200]).execute()
    return apagadas


def inserir_material_fonte(registros: list) -> dict:
    if not registros:
        return {'inseridos': 0, 'duplicados': 0}
    registros = [{**r, 'materia': canonizar_materia(r.get('materia'))} for r in registros]
    supabase = get_supabase()
    inseridos = 0
    for i in range(0, len(registros), LOTE_UPSERT):
        lote = registros[i:i + LOTE_UPSERT]
        resultado = (
            supabase.table('material_fonte')
            .upsert(lote, on_conflict='concurso,arquivo_origem,hash_conteudo', ignore_duplicates=True)
            .execute()
        )
        inseridos += len(resultado.data)
    return {'inseridos': inseridos, 'duplicados': len(registros) - inseridos}


ORIGENS_CURADAS = ('banco_real', 'simulado_migrado')


def listar_questoes_curadas(concurso: str = None, materia: str = None, origem: str = None, status: str = None) -> list:
    supabase = get_supabase()
    consulta = (
        supabase.table('questoes')
        .select('id, concurso, materia, tema, origem, formato, status, banca_ano, enunciado, arquivo_origem, hash_conteudo')
    )
    consulta = consulta.in_('origem', [origem] if origem else list(ORIGENS_CURADAS))
    if concurso:
        consulta = consulta.eq('concurso', resolver_concurso(concurso))
    if materia:
        consulta = consulta.ilike('materia', canonizar_materia(materia))
    if status:
        consulta = consulta.eq('status', status)
    linhas = _buscar_todas(consulta.order('id'))
    for linha in linhas:
        if linha.get('enunciado') and len(linha['enunciado']) > 200:
            linha['enunciado'] = linha['enunciado'][:200] + '...'
    linhas.sort(key=lambda x: (x['concurso'], x['materia']))
    return linhas


def excluir_questoes_curadas(ids: list) -> list:
    """So apaga questao de origem banco_real/simulado_migrado - nunca deixa essa pagina
    apagar mestre_questoes/revisao_farol por engano (aquelas tem fluxo de revisao proprio
    no chat, nao devem ser tocadas por aqui)."""
    if not ids:
        return []
    supabase = get_supabase()
    apagadas = []
    for i in range(0, len(ids), 200):
        apagadas += (
            supabase.table('questoes').select('*').in_('id', ids[i:i + 200])
            .in_('origem', list(ORIGENS_CURADAS)).execute().data
        )
    ids_validos = [linha['id'] for linha in apagadas]
    for i in range(0, len(ids_validos), 200):
        supabase.table('questoes').delete().in_('id', ids_validos[i:i + 200]).execute()
    return apagadas


def inserir_questoes_curadas(registros: list) -> dict:
    """Upsert em questoes. Questao de material oficial (banco_real/simulado_migrado) ja foi
    verificada por quem produziu o material, entao entra aprovada - exceto quando depende de
    imagem/figura ausente no texto extraido do PDF (heuristica de importar_simulados.py)."""
    if not registros:
        return {'inseridos': 0, 'duplicados': 0}
    from importar_simulados import depende_de_imagem  # noqa: E402 (mesmo PYTHONPATH de geracao)

    preparados = []
    for registro in registros:
        registro = dict(registro)
        registro['materia'] = canonizar_materia(registro.get('materia'))
        registro['status'] = 'pendente_revisao' if (depende_de_imagem(registro) or problemas_questao_curada(registro)) else 'aprovada'
        preparados.append(registro)

    supabase = get_supabase()
    inseridos = 0
    for i in range(0, len(preparados), LOTE_UPSERT):
        lote = preparados[i:i + LOTE_UPSERT]
        resultado = (
            supabase.table('questoes')
            .upsert(lote, on_conflict='concurso,hash_conteudo', ignore_duplicates=True)
            .execute()
        )
        inseridos += len(resultado.data)
    return {'inseridos': inseridos, 'duplicados': len(preparados) - inseridos}


# ---------------------------------------------------------------------------------------------
# cache das listas (definido no fim: as funcoes do modulo chamam listar_temas etc. pelo nome
# global, entao passam a usar a versao com cache sem mudar nada nelas)
_listar_temas_banco = listar_temas
_listar_materias_geracao_banco = listar_materias_geracao
_listar_materias_banco = listar_materias


def listar_temas(concurso: str) -> list[tuple]:
    return list(_em_cache(('temas', resolver_concurso(concurso)), lambda: _listar_temas_banco(concurso)))


def listar_materias_geracao(concurso: str) -> list:
    return list(_em_cache(('materias_geracao', resolver_concurso(concurso)), lambda: _listar_materias_geracao_banco(concurso)))


def listar_materias(concurso: str) -> list:
    return list(_em_cache(('materias', resolver_concurso(concurso)), lambda: _listar_materias_banco(concurso)))


def _limpa_cache_depois(funcao):
    @wraps(funcao)
    def envolvida(*args, **kwargs):
        try:
            return funcao(*args, **kwargs)
        finally:
            limpar_cache_listas()
    return envolvida


inserir_material_fonte = _limpa_cache_depois(inserir_material_fonte)
inserir_questoes_curadas = _limpa_cache_depois(inserir_questoes_curadas)
excluir_material_fonte = _limpa_cache_depois(excluir_material_fonte)
excluir_questoes_curadas = _limpa_cache_depois(excluir_questoes_curadas)
revisar_questao = _limpa_cache_depois(revisar_questao)
