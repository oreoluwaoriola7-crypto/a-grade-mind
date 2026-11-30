"""Forgiving objective-PDF parsing and deterministic marking. No network or database.

Teachers upload their own papers, so anything the parser is unsure about becomes a question flagged
for the teacher to fix on the review screen instead of a rejected upload."""
import re
from decimal import Decimal, ROUND_HALF_UP

# Odd spaces PDF extractors emit (non-breaking, thin, ideographic, zero-width ...).
_SPACES = re.compile(r'[   -   　\t]')
_ZERO_WIDTH = re.compile(r'[​-‍﻿]')
# "Answer key", "ANSWERS:", "Marking scheme" ... either alone on a line or followed by the key itself.
# A short prefix such as "Teacher's" or "Correct" is allowed before the heading.
_KEY_HEAD = re.compile(
    r"(?im)^[ ]*(?:(?:teachers?[’'`]?s?|correct|official|final|the)[ ]+){0,2}"
    r'(?:answer[ ]*keys?|answers|answer[ ]*sheet|marking[ ]*scheme|key)[ ]*[:.\-–—]?[ ]*(?=$|\d)')
# Pairs may be split across lines ("1\nC") when the key is a table. An entry may also say that no
# option is correct ("3 NO VALID OPTION"); that question is then flagged for the teacher.
_VOID = r'no[ ]+(?:valid|correct)[ ]+(?:option|answer)|void(?:ed)?|cancell?ed|nullified'
_KEY_ANS = r'(?:\(?([a-e])\)?(?![a-z])|(' + _VOID + r'))'
_KEY_PAIR = re.compile(r'(?i)(?<!\d)(\d{1,3})\s*[.):\-–=]?\s*' + _KEY_ANS)
# The rest of a "1. C 11. C ..." line inside a key table, so it is not mistaken for question 1.
_KEY_LINE = re.compile(r'(?i)\s*(?:\(?[a-e]\)?(?![a-z])|' + _VOID + r')'
                       r'(?:[\s,;]+\d{1,3}\s*[.):\-–=]?\s*(?:\(?[a-e]\)?(?![a-z])|' + _VOID + r'))*[\s,;.]*')
# Characters that mean the PDF lost a symbol (a missing-glyph box or a replacement character).
_BROKEN = re.compile('[■□�]')
# "1.", "1)", "Q1.", "Question 1:" at the start of a line. A decimal like "2.5" is not a question.
_HEAD = re.compile(r'(?im)^[ ]*(?:q(?:uestion)?[ ]*\.?[ ]*)?(\d{1,3})[ ]*[.):](?!\d)[ ]*')
# "SECTION B", "PART II: Theory", "Theory questions": the end of the question before it.
_SECTION = re.compile(r'(?im)^[ ]*(?:section|part)[ ]+(?:[a-h]|[ivx]{1,4}|\d)\b[^\n]*$'
                      r'|^[ ]*(?:theory|essay)[ ]+(?:questions?|section)\b[^\n]*$'
                      r'|^[ \-–—_*=~.]*end[ ]+of[ ]+(?:the[ ]+)?(?:questions?|paper|test|exam(?:ination)?|section)\b[^\n]*$')
# Inline answer lines: "Answer: B", "Ans - (b).", "Correct answer = B". May be merged onto an option line.
_INLINE = re.compile(r'(?i)(?:^|(?<=\s))(?:correct[ ]+answer|answer|ans)[ ]*[:\-–=][ ]*\(?([a-e])\)?'
                     r'(?:(?:[.)]|[ ]+[(\-–—:])[^\n]*)?[ ]*$', re.M)
# ^ also accepts "Answer: C. Paramecium" and "Answer: C (20 N)" (letter followed by the option text).
# Page furniture at the top/bottom of a page: "Page 2", "Page 2 of 5", "- 2 -", "2/5", or a bare "2".
_PAGE_NO = re.compile(r'(?i)^[ ]*(?:page[ ]*\d{1,3}(?:[ ]*(?:of|/)[ ]*\d{1,3})?|[-–][ ]*\d{1,3}[ ]*[-–]|\d{1,3}[ ]*/[ ]*\d{1,3}|\d{1,3})[ ]*$')
_ENDS_WITH_MARKER = re.compile(r'(?:^|\s)\(?[A-Ea-e][.)]$|^[ ]*(?:q(?:uestion)?[ ]*)?\d{1,3}[.):]$', re.I)
# Lines that are content (an option or a numbered question), so never running headers/footers.
_CONTENT_LINE = re.compile(r'^[ ]*(?:\(?[A-Ea-e][.)]|(?:q(?:uestion)?[ ]*)?\d{1,3}[.):])', re.I)
_EDGE = 3  # lines at the top/bottom of a page checked for repeated headers and footers


def _running_lines(pages):
    """Text repeated at the top or bottom of two or more pages, e.g. "JAMB Mathematics Practice"."""
    if len(pages) < 2:
        return set()
    seen = {}
    for lines in pages:
        content = [l.strip() for l in lines if l.strip()]
        for line in set(content[:_EDGE] + content[-_EDGE:]):
            seen[line] = seen.get(line, 0) + 1
    # An "Answer: C" line that happens to end several pages is an answer, not a footer.
    return {l for l, n in seen.items()
            if n >= 2 and not _CONTENT_LINE.match(l) and not _PAGE_NO.match(l) and not _INLINE.search(l)}


def _normalise(text):
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = _ZERO_WIDTH.sub('', _SPACES.sub(' ', text))
    text = text.replace('（', '(').replace('）', ')').replace('．', '.')
    split = [[l.rstrip() for l in page.split('\n')] for page in text.split('\f')]
    running = _running_lines(split)
    pages = []
    for lines in split:
        # Drop blank lines, repeated headers/footers and page numbers at the edges of a page. A page
        # number is kept when it is the text of an option whose letter sits alone above it ("D.\n6").
        for _ in range(_EDGE + 1):
            while lines and not lines[0].strip():
                lines.pop(0)
            if lines and (lines[0].strip() in running or _PAGE_NO.match(lines[0])):
                lines.pop(0)
        for _ in range(_EDGE + 1):
            while lines and not lines[-1].strip():
                lines.pop()
            if lines and lines[-1].strip() in running:
                lines.pop()
            elif len(lines) > 1 and _PAGE_NO.match(lines[-1]) and not _ENDS_WITH_MARKER.search(lines[-2].strip()):
                lines.pop()
        pages.append('\n'.join(lines))
    return '\n'.join(pages)


def _options(chunk):
    """Find option markers A, B, C, D (, E) in order; stray letters elsewhere are ignored."""
    found, pos = [], 0
    for letter in 'abcde':
        # "(A) x", "A. x", "A) x", or "A.x" at the start of a line (so "e.g." mid-sentence is not option E).
        m = re.compile(r'(?:^|(?<=\s))\(' + letter + r'\)[ ]*|(?:^|(?<=\s))' + letter + r'[ ]*[.)](?:[ ]+|\n[ ]*)'
                       r'|^[ ]*' + letter + r'[ ]*[.)](?=\S)', re.I | re.M).search(chunk, pos)
        if not m:
            break
        found.append((letter, m))
        pos = m.end()
    return found


def _pick_heads(text):
    """Numbered lines that start questions. Numbers must increase, so a stray "3)" inside a question
    is not a new question. A numbered list before the first real question (cover-page instructions
    such as "1. Answer all questions") is dropped when the numbering starts again at 1."""
    heads, last, has_options = [], 0, False
    matches = list(_HEAD.finditer(text))
    for i, h in enumerate(matches):
        n = int(h.group(1))
        nxt = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        if n == 1 and heads and not has_options:
            heads, last = [], 0          # everything so far was instructions, not questions
        if n > last:
            heads.append(h)
            last = n
            has_options = has_options or len(_options(text[h.end():nxt])) >= 2
    return heads


def parse_objectives(text, notes=None):
    """Return the questions found. Messages for the teacher (skipped items etc.) are added to `notes`."""
    notes = [] if notes is None else notes
    if len(text) > 600000:
        raise ValueError('This PDF has too much text. Split it into smaller tests.')
    text = _normalise(text)
    key, conflicts = {}, set()  # question number -> letter, or None when the key says no option is correct
    head = _KEY_HEAD.search(text)
    if head:
        # The key runs to the end when it follows the questions, or up to question 1 when it comes
        # first. A "1. C" line inside a key table is a key entry, not question 1.
        end = len(text)
        for h in _HEAD.finditer(text, head.end()):
            line_end = text.find('\n', h.end())
            rest = text[h.end():line_end if line_end >= 0 else len(text)]
            if int(h.group(1)) == 1 and not _KEY_LINE.fullmatch(rest):
                end = h.start()
                break
        pairs = _KEY_PAIR.findall(text[head.end():end])
        if pairs:  # a heading like "Answers" with no key under it is just text
            text = text[:head.start()] + '\n' + text[end:]
        for number, letter, void in pairs:
            number = str(int(number))
            value = letter.lower() or None
            if number in key and key[number] != value:
                conflicts.add(number)
            key[number] = value

    heads = _pick_heads(text)
    if not heads:
        raise ValueError('No numbered questions were found. Number each question at the start of a line '
                         '(e.g. "1. What is ...?") with its options on the lines below.')

    questions, skipped = [], []
    for i, h in enumerate(heads):
        number = str(int(h.group(1)))
        chunk = text[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        section = _SECTION.search(chunk)
        if section:  # "SECTION B: Theory" ends the question before it
            chunk = chunk[:section.start()]
        chunk = chunk.strip()
        answer = key.get(number)
        voided = number in key and answer is None
        problems = []
        if number in conflicts:
            problems.append('The answer key gives two different answers for this question. Choose the right one.')
            answer = None
        inline = list(_INLINE.finditer(chunk))
        if inline:
            given = inline[-1].group(1).lower()
            if answer and given != answer:
                problems.append(f'The answer under the question ({given.upper()}) and the answer key '
                                f'({answer.upper()}) disagree. Choose the right one.')
                answer = None
            elif number not in conflicts:
                answer = given
            for m in reversed(inline):
                chunk = chunk[:m.start()] + chunk[m.end():]
            chunk = chunk.strip()
        matches = _options(chunk)
        if len(matches) < 2:
            skipped.append(number)  # instructions, a theory question or a heading, not an objective item
            continue
        stem = chunk[:matches[0][1].start()].strip()
        options = {l: re.sub(r'\s*\n\s*', ' ', chunk[m.end():matches[j + 1][1].start() if j + 1 < len(matches) else len(chunk)]).strip()
                   for j, (l, m) in enumerate(matches)}
        stem = re.sub(r'[ ]*\n[ ]*', ' ', stem)
        if len(stem) < 3:
            problems.append('The question text could not be read. Type it in.')
            stem = stem or '(question text missing)'
        for letter, value in options.items():
            if not value:
                problems.append(f'Option {letter.upper()} is blank. Type it in.')
                options[letter] = '(blank)'
        if answer and answer not in options:
            problems.append(f'The answer given ({answer.upper()}) is not one of the options. Choose the right one.')
            answer = None
        if problems:
            answer = None  # the review screen highlights unanswered questions, so the teacher looks at it
        broken = bool(_BROKEN.search(stem) or any(_BROKEN.search(v) for v in options.values()))
        if voided:
            note = 'The answer key says no option is correct. Fix this question in the PDF, or choose an answer.'
        elif problems:
            note = ' '.join(problems)
        elif broken:
            note = 'Some symbols (■) were lost when this PDF was made. Check the question before publishing.'
        elif not answer:
            note = 'No answer was found for this question. Choose the correct option.'
        else:
            note = 'Answer supplied in the teacher’s PDF.'
        questions.append({'id': f'q{number}', 'text': stem, 'options': options, 'correctAnswer': answer or '',
                          'explanation': note, 'needs_review': not answer or broken or bool(problems),
                          'voided': voided, 'broken_symbols': broken,
                          'key_source': 'teacher_pdf' if answer else ('teacher_pdf_void' if voided else 'pending'),
                          'max_marks': 1})
    if not questions:
        raise ValueError('No objective questions with options were found. Put each option on its own line '
                         'starting with A., B., C., D. under its question.')
    if len(questions) > 200:
        raise ValueError(f'This PDF has {len(questions)} questions. Split it into tests of up to 200 questions.')
    if skipped:
        notes.append(f'Skipped item(s) {", ".join(skipped[:15])}{" ..." if len(skipped) > 15 else ""}: '
                     'no A/B/C/D options were found, so they were treated as instructions or theory, not questions.')
    review = [q['id'][1:] for q in questions if q['needs_review']]
    if review:
        notes.append(f'Question(s) {", ".join(review[:15])}{" ..." if len(review) > 15 else ""} '
                     'need your attention before publishing (highlighted below).')
    return questions
