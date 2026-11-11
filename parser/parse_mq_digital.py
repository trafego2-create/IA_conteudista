import pypdf, re, json, sys, hashlib, os

try:
    import docx
except ImportError:
    docx = None


def norm(s):
    return re.sub(r'\s+', ' ', s).strip()


def _chave_moldura(linha):
    return re.sub(r'\d+', '#', norm(linha))


def remover_moldura_de_pagina(paginas):
    """Cabecalho/rodape de pagina ("Português CESGRANRIO" + numero, "QUESTÕES COMENTADAS – X")
    caia dentro do enunciado/alternativa sempre que a questao atravessava a pagina (achado real:
    alternativa C = "1.524,00 Matemática Financeira CESGRANRIO 15"). Moldura = linha que aparece
    entre as 3 primeiras ou 3 ultimas linhas nao vazias de pelo menos 30% das paginas (numero de
    pagina vira '#', entao "15" e "16" contam como a mesma linha). So mexe no topo/fim de cada
    pagina - linha igual no meio do texto (ex.: "Gabarito: C") nunca e tocada."""
    if len(paginas) < 4:
        return paginas
    bordas = []
    for texto in paginas:
        linhas = [l for l in texto.splitlines() if l.strip()]
        bordas.append({_chave_moldura(l) for l in linhas[:3] + linhas[-3:]})
    contagem = {}
    for chaves in bordas:
        for k in chaves:
            contagem[k] = contagem.get(k, 0) + 1
    limite = max(3, int(len(paginas) * 0.3))
    estrutura = re.compile(r'^(?:[A-E]\)|QUEST|COMENT|GABARITO|\(\s*\))', re.IGNORECASE)
    moldura = {k for k, n in contagem.items() if n >= limite and not estrutura.match(k)}
    if not moldura:
        return paginas
    limpas = []
    for texto in paginas:
        linhas = texto.splitlines()
        idx = [i for i, l in enumerate(linhas) if l.strip()]
        borda = set(idx[:3] + idx[-3:])
        limpas.append('\n'.join(
            l for i, l in enumerate(linhas) if not (i in borda and _chave_moldura(l) in moldura)
        ))
    return limpas


def load_text(path):
    if path.lower().endswith('.docx'):
        if docx is None:
            raise ImportError('python-docx nao instalado - necessario pra ler .docx')
        documento = docx.Document(path)
        return '\n'.join(p.text for p in documento.paragraphs)
    reader = pypdf.PdfReader(path)
    return '\n'.join(remover_moldura_de_pagina([(p.extract_text() or '') for p in reader.pages]))


NUMERO_QUEBRADO_RE = re.compile(r'(QUEST[AÃ]O\s*\d+) (\d+)(?=\s*[:.\-–])', re.IGNORECASE)


def juntar_numero_quebrado(texto):
    """A extracao do pypdf parte numero de questao com espaco ("QUESTAO 6 4:", "QUESTAO 0 7 -")
    em ~1/3 dos PDFs MQ Digital - sem juntar, a 64 vira 6 e pega o comentario da 6."""
    return NUMERO_QUEBRADO_RE.sub(r'\1\2', texto)


def parse_filename(path):
    """'01 - INSS - MQ DIGITAL - Ética no Serviço Público.pdf' -> (INSS, Ética no Serviço Público)
    'TJSP - MQ DIGITAL - Dir Administrativo.pdf' -> (TJSP, Dir Administrativo) (sem numero de ordem)."""
    base = os.path.splitext(os.path.basename(path))[0]
    m = re.match(r'^(?:\d+\s*-\s*)?([A-ZÀ-Ú]+)\s*-\s*MQE?\s*DIGITAL\s*-\s*(.+)$', base, re.IGNORECASE)
    if not m:
        raise ValueError(f'nome de arquivo fora do padrao esperado: {base!r}')
    return norm(m.group(1)).upper(), norm(m.group(2))


def parse_sumario(text):
    """Mesmo formato de linha-guia usado nas apostilas Esquematizada."""
    temas = []
    for line in text.splitlines():
        m = re.match(r'^(.*?)\s*\.{2,}\s*(\d+)\s*$', line.strip())
        if m:
            tema = m.group(1).rstrip('. ').strip()
            if tema:
                temas.append(norm(tema))
    return temas


def split_sumario_and_body(text):
    m = re.search(r'\n\s*Sum[aá]rio\s*\n', text, re.IGNORECASE)
    if not m:
        # alguns .docx nao tem secao de Sumario (diferente dos PDFs) - degrada
        # graciosamente: sem sumario nao da pra ancorar 'tema' (fica None pra
        # todo mundo), mas a extracao de enunciado/comentario/gabarito nao
        # depende disso, continua funcionando normalmente
        return '', text
    sumario_start = m.end()
    # sumario termina no proximo heading real (primeira linha em CAIXA ALTA
    # que nao seja uma entrada de sumario, ou ate 40 linhas de distancia)
    depois = text[sumario_start:]
    sumario_lines = []
    body_start_offset = None
    cursor = 0
    for line in depois.splitlines(keepends=True):
        stripped = line.strip()
        if re.match(r'^.*\.{2,}\s*\d+\s*$', stripped):
            sumario_lines.append(stripped)
        elif stripped == '' or stripped.isdigit():
            pass
        else:
            body_start_offset = cursor
            break
        cursor += len(line)
    if body_start_offset is None:
        raise ValueError('corpo do documento nao encontrado apos o sumario')
    return '\n'.join(sumario_lines), depois[body_start_offset:]


def _padrao_espaco_flexivel(texto):
    # heading longo quebra linha no corpo do PDF ("DOS CRIMES CONTRA A \nADMINISTRACAO PUBLICA")
    # mas aparece numa linha so no sumario - busca literal nunca achava e o tema anterior
    # "vazava" pra todas as questoes seguintes
    return re.compile(r'\s+'.join(re.escape(p) for p in texto.split()))


def locate_temas(body, temas):
    """Posicao da primeira ocorrencia de cada heading de tema no corpo, na ordem do sumario."""
    anchors = []
    search_from = 0
    for tema in temas:
        m = _padrao_espaco_flexivel(tema).search(body, search_from)
        if not m:
            # tolera pequenas divergencias de acentuacao: procura so pelo prefixo
            prefix = tema[:max(8, int(len(tema) * 0.6))]
            m = _padrao_espaco_flexivel(prefix).search(body, search_from)
        if m:
            anchors.append((m.start(), tema))
            search_from = m.start() + 1
    return anchors


def tema_of(pos, anchors):
    tema = None
    for anchor_pos, anchor_tema in anchors:
        if anchor_pos <= pos:
            tema = anchor_tema
        else:
            break
    return tema


QUESTAO_ENUNCIADO_RE = re.compile(
    # \b depois do numero e obrigatorio: sem ele, o motor de regex faz
    # backtracking de \d+ (ex.: captura so "0" de "01") so pra escapar do
    # lookahead negativo, gerando matches truncados/falsos. O \b forca o
    # numero inteiro a ser consumido antes de checar o lookahead.
    # O lookahead em si evita casar com o cabecalho "QUESTAO NN\nCOMENTARIO:"
    # do bloco de comentarios (mesmo padrao de numero, contexto diferente).
    # O lookahead vale com ou sem quebra de linha ("QUESTAO 22 COMENTARIO:" na mesma linha
    # tambem aparece). A banca entre parenteses e separada em separar_banca().
    r'QUEST[AÃ]O\s*0*(\d+)\b(?!\s*[:.\-–]?\s*COMENT[AÁ]RIO)\s*[:.\-–]?\s*',
    re.IGNORECASE,
)
ALTERNATIVA_ANTES_DO_FECHA_RE = re.compile(r'\n\s*[A-E]$')
TEM_MINUSCULA_RE = re.compile(r'[a-zà-ú]')


def separar_banca(bloco):
    """'(VUNESP - 2019 - CARGO) Enunciado...' -> ('VUNESP - 2019 - CARGO', 'Enunciado...').
    A banca as vezes nao fecha o parentese ("( VUNESP – 2019 - SEDUC-SP -\\nSUPERVISOR DE
    ENSINO\\nHilário...") - procurar o ')' sem limite engolia o enunciado inteiro ate o ')' do
    "A)" e a alternativa A ia parar no enunciado (37 questoes reais). Aceita o ')' se estiver
    perto (ate 250 chars / 4 linhas) e nao for o de uma alternativa; senao a banca e a 1a linha
    mais as linhas seguintes sem minuscula (cargo em caixa alta, ano)."""
    s = bloco.lstrip()
    if not s.startswith('('):
        return None, bloco
    fecha = s.find(')')
    if 0 < fecha <= 250 and s.count('\n', 0, fecha) <= 3 and not ALTERNATIVA_ANTES_DO_FECHA_RE.search(s[:fecha]):
        return norm(s[1:fecha]) or None, s[fecha + 1:]
    linhas = s[1:].split('\n')
    usadas = 1
    while usadas < len(linhas) and usadas < 3 and linhas[usadas].strip() and not TEM_MINUSCULA_RE.search(linhas[usadas]):
        usadas += 1
    return norm(' '.join(linhas[:usadas])) or None, '\n'.join(linhas[usadas:])
QUESTAO_COMENTARIO_RE = re.compile(
    # pontuacao apos "QUESTAO NN", "COMENTARIO(S)" e "GABARITO" varia entre arquivos (":" as
    # vezes presente, as vezes nao) - todos os 3 pontos ficam opcionais, tolerando as duas formas.
    # Sem \s* antes do grupo do comentario: quando o comentario e vazio no PDF (era imagem), o
    # \s* engolia a quebra antes do "GABARITO A" e o casamento ia ate o GABARITO da questao
    # seguinte - a questao ficava com comentario E gabarito da proxima (achado real: Word/mala
    # direta gravada com gabarito B, o certo e D).
    r'QUEST[AÃ]O\s*0*(\d+)\s*[:.\-–]?\s*\n\s*COMENT[AÁ]RIOS?[ \t]*:?(.*?)\n\s*GABARITO\s*:?\s*([^\n]+)',
    re.IGNORECASE | re.DOTALL,
)
FIM_DE_ENUNCIADO_RE = re.compile(
    # a ultima questao antes do bloco de comentarios nao tem "proxima questao" pra limitar o
    # bloco - sem esse corte o enunciado invadia os comentarios e as linhas "A) INCORRETA..."
    # viravam alternativas (achado real: id 674/966)
    r'\n\s*COMENT[AÁ]RIOS?\s*:?\s*\n|QUEST[AÃ]O\s*\d+\s*[:.\-–]?\s*COMENT[AÁ]RIO',
    re.IGNORECASE,
)
ALTERNATIVA_MARCADOR_RE = re.compile(r'^([A-E])\)\s*', re.MULTILINE)
ALTERNATIVA_INLINE_RE = re.compile(r'(?<=[ \t])([A-E])\)[ \t]+')
CERTO_ERRADO_RE = re.compile(r'\(\s*\)\s*Certo', re.IGNORECASE)


def extrair_alternativas(bloco):
    """Cada alternativa vai de um marcador 'X)' ate o proximo (ou ate o fim do bloco) -
    nao ate o fim da LINHA. Alternativas reais quase sempre quebram em varias linhas no
    PDF (paragrafos inteiros, as vezes quase identicos de proposito, pegadinha classica de
    banca) - pegar so a primeira linha truncava o texto de cada opcao no meio da frase."""
    marcadores = list(ALTERNATIVA_MARCADOR_RE.finditer(bloco))
    if len(marcadores) < 3:
        return None, None
    # alternativas curtas em duas colunas saem do PDF como "A) 50%. D) 62,5%." na mesma linha:
    # so o marcador de inicio de linha era visto, D/E grudavam em A/B (134 questoes reais).
    # Letra faltando que aparece UMA vez no meio da linha, depois do primeiro marcador, entra.
    letras = {m.group(1) for m in marcadores}
    faltando = [l for l in 'ABCDE' if l not in letras]
    for letra in faltando:
        inline = [m for m in ALTERNATIVA_INLINE_RE.finditer(bloco, marcadores[0].start())
                  if m.group(1) == letra]
        if len(inline) == 1:
            marcadores.append(inline[0])
    marcadores.sort(key=lambda m: m.start())
    alternativas = {}
    for i, m in enumerate(marcadores):
        letra = m.group(1)
        if letra in alternativas:
            return None, None
        fim = marcadores[i + 1].start() if i + 1 < len(marcadores) else len(bloco)
        alternativas[letra] = norm(bloco[m.end():fim])
    return marcadores[0].start(), dict(sorted(alternativas.items()))


def parse_enunciados(body):
    """Retorna lista de dicts: numero, banca_ano, enunciado, formato, alternativas, pos."""
    matches = list(QUESTAO_ENUNCIADO_RE.finditer(body))
    registros = []
    for i, m in enumerate(matches):
        numero = int(m.group(1))
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        bloco = body[start:end]
        corte = FIM_DE_ENUNCIADO_RE.search(bloco)
        if corte:
            bloco = bloco[:corte.start()]
        banca_ano, bloco = separar_banca(bloco)

        formato = None
        enunciado = bloco

        primeira_pos, alternativas = extrair_alternativas(bloco)
        ce_match = CERTO_ERRADO_RE.search(bloco)
        if alternativas:
            formato = 'abcde'
            enunciado = bloco[:primeira_pos]
        elif ce_match:
            formato = 'certo_errado'
            enunciado = bloco[:ce_match.start()]

        registros.append({
            'numero': numero,
            'banca_ano': banca_ano,
            'enunciado': norm(enunciado),
            'formato': formato,
            'alternativas': alternativas,
            'pos': m.start(),
        })
    return registros


def comentarios_texto(body):
    """O documento intercala secoes (enunciados de uma secao, heading
    "COMENTARIOS", comentarios da mesma secao, enunciados da proxima secao,
    e por vezes nem repete o heading pra secao seguinte). So existe garantia
    de UM heading "COMENTARIOS" antes do primeiro bloco de comentarios - dali
    pra frente e so procurar pelo padrao "QUESTAO NN\\nCOMENTARIO:...Gabarito:"
    em todo o resto do documento, que e auto-delimitado e ignora com seguranca
    qualquer enunciado de secao seguinte no meio do caminho."""
    m = re.search(r'\n\s*COMENT[AÁ]RIOS\s*:?\s*\n', body, re.IGNORECASE)
    if not m:
        raise ValueError('secao "COMENTARIOS" nao encontrada')
    return body[m.end():]


def parse_comentarios(trecho):
    """Retorna lista ordenada de (numero_local, comentario, gabarito_bruto).

    A numeracao das questoes reinicia a cada secao/decreto, tanto no bloco de
    enunciados quanto no bloco de comentarios - nao da pra casar pelo numero
    isolado (colide entre secoes)."""
    out = []
    for cm in QUESTAO_COMENTARIO_RE.finditer(trecho):
        numero = int(cm.group(1))
        comentario = norm(cm.group(2))
        gabarito_bruto = norm(cm.group(3))
        out.append((numero, comentario, gabarito_bruto))
    return out


def alinhar_por_numero(enunciados, comentarios):
    """Casa enunciado com comentario pela maior subsequencia comum dos numeros, na ordem do
    documento. A numeracao reinicia a cada secao dos dois lados, entao numero sozinho colide
    entre secoes; e casar por bloco de secao quebra quando o PDF tem artefato que cria
    reinicio falso (ex.: "QUESTAO 40" extraido como "4 0") ou item faltando de um lado -
    tanto zip() posicional quanto casar bloco por sobreposicao de numeros (ignora a ordem)
    grudavam comentarios de uma secao nas questoes de outra. Alinhamento por ordem isola o
    item problematico: ele fica sem par e o resto segue casado. Retorna {indice_enunciado:
    comentario}."""
    a = [e['numero'] for e in enunciados]
    b = [c[0] for c in comentarios]
    n, m = len(a), len(b)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        linha, abaixo = dp[i], dp[i + 1]
        for j in range(m - 1, -1, -1):
            linha[j] = abaixo[j + 1] + 1 if a[i] == b[j] else max(abaixo[j], linha[j + 1])
    pares, i, j = {}, 0, 0
    while i < n and j < m:
        if a[i] == b[j] and dp[i][j] == dp[i + 1][j + 1] + 1:
            pares[i] = comentarios[j]
            i += 1
            j += 1
        elif dp[i + 1][j] >= dp[i][j + 1]:
            i += 1
        else:
            j += 1
    return pares


def normalizar_gabarito(formato, gabarito_bruto, alternativas):
    g = gabarito_bruto.strip().upper().rstrip('.')
    if formato == 'certo_errado':
        if g.startswith('C'):
            return 'CERTO'
        if g.startswith('E'):
            return 'ERRADO'
        return None
    if formato == 'abcde':
        if g in (alternativas or {}):
            return g
        letra = g[:1]
        if letra in (alternativas or {}):
            return letra
        return None
    return None


def parse_mq_digital(path, concurso=None, materia=None, arquivo_origem=None):
    """`arquivo_origem` eh o nome original do arquivo (pro caso de `path` ser um
    caminho temporario, ex.: upload via /material, onde o nome em disco nao tem
    nenhuma relacao com o nome que o usuario enviou)."""
    nome_origem = arquivo_origem or os.path.basename(path)
    if concurso is None or materia is None:
        f_concurso, f_materia = parse_filename(nome_origem)
        concurso = concurso or f_concurso
        materia = materia or f_materia
    arquivo_origem = nome_origem

    full_text = juntar_numero_quebrado(load_text(path))
    sumario_text, body = split_sumario_and_body(full_text)
    temas = parse_sumario(sumario_text)
    anchors = locate_temas(body, temas)

    enunciados = parse_enunciados(body)
    comentarios = parse_comentarios(comentarios_texto(body))

    pares = alinhar_por_numero(enunciados, comentarios)

    registros = []
    falhas = []

    for indice, e in enumerate(enunciados):
        numero = e['numero']
        if e['formato'] is None:
            falhas.append({'numero': numero, 'motivo': 'formato nao identificado (nem abcde nem certo_errado)'})
            continue
        if indice not in pares:
            falhas.append({'numero': numero, 'motivo': 'sem comentario/gabarito correspondente'})
            continue
        _, comentario, gabarito_bruto = pares[indice]
        gabarito = normalizar_gabarito(e['formato'], gabarito_bruto, e['alternativas'])
        if gabarito is None:
            falhas.append({'numero': numero, 'motivo': f'gabarito bruto nao reconhecido: {gabarito_bruto!r}'})
            continue

        enunciado_completo = e['enunciado']
        registros.append({
            'concurso': concurso,
            'materia': materia,
            'tema': tema_of(e['pos'], anchors),
            'origem': 'banco_real',
            'formato': e['formato'],
            'banca_ano': e['banca_ano'],
            'texto_auxiliar': None,
            'enunciado': enunciado_completo,
            'alternativas': e['alternativas'],
            'gabarito': gabarito,
            'comentario': comentario,
            'arquivo_origem': arquivo_origem,
            'hash_conteudo': hashlib.sha256(enunciado_completo.encode('utf-8')).hexdigest(),
        })

    return registros, falhas


if __name__ == '__main__':
    src = sys.argv[1]
    out_path = sys.argv[2]
    registros, falhas = parse_mq_digital(src)
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(registros, f, ensure_ascii=False, indent=2)
    print(f'{len(registros)} questoes extraidas, {len(falhas)} falhas -> {out_path}')
    for fa in falhas:
        print(' FALHA:', fa)
