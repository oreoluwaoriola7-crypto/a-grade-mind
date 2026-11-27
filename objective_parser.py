"""Strict objective-PDF parsing and deterministic marking. No network or database."""
import re
from decimal import Decimal, ROUND_HALF_UP

# Odd spaces PDF extractors emit (non-breaking, thin, ideographic, zero-width ...).
_SPACES = re.compile(r'[   -   　\t]')
_ZERO_WIDTH = re.compile(r'[​-‍﻿]')
# "Answer key", "ANSWERS:", "Marking scheme" ... either alone on a line or followed by the key itself.
_KEY_HEAD = re.compile(
    r'(?im)^[ ]*(?:answer[ ]*keys?|answers|answer[ ]*sheet|marking[ ]*scheme|key)[ ]*[:.\-–—]?[ ]*(?=$|\d)')
_KEY_PAIR = re.compile(r'(?i)(?<!\d)(\d{1,3})[ ]*[.):\-–=]?[ ]*\(?([a-e])\)?(?![a-z])')
# "1.", "1)", "Q1.", "Question 1:" at the start of a line. A decimal like "2.5" is not a question.
_HEAD = re.compile(r'(?im)^[ ]*(?:q(?:uestion)?[ ]*\.?[ ]*)?(\d{1,3})[ ]*[.):](?!\d)[ ]*')
# Inline answer lines: "Answer: B", "Ans - (b).", "Correct answer = B". May be merged onto an option line.
_INLINE = re.compile(r'(?i)(?:^|(?<=\s))(?:correct[ ]+answer|answer|ans)[ ]*[:\-–=][ ]*\(?([a-e])\)?(?:[.)][^\n]*)?[ ]*$', re.M)
# ^ also accepts "Answer: C. Paramecium" (letter followed by the option text).
# Page furniture at the top/bottom of a page: "Page 2", "Page 2 of 5", "- 2 -", "2/5", or a bare "2".
_PAGE_NO = re.compile(r'(?i)^[ ]*(?:page[ ]*\d{1,3}(?:[ ]*(?:of|/)[ ]*\d{1,3})?|[-–][ ]*\d{1,3}[ ]*[-–]|\d{1,3}[ ]*/[ ]*\d{1,3}|\d{1,3})[ ]*$')
_ENDS_WITH_MARKER = re.compile(r'(?:^|\s)\(?[A-Ea-e][.)]$|^[ ]*(?:q(?:uestion)?[ ]*)?\d{1,3}[.):]$', re.I)


def _normalise(text):
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = _ZERO_WIDTH.sub('', _SPACES.sub(' ', text))
    text = text.replace('（', '(').replace('）', ')').replace('．', '.')
    pages = []
    for page in text.split('\f'):
        lines = [l.rstrip() for l in page.split('\n')]
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        # Drop a page number at the start or end of a page, unless it is the text of an option
        # whose letter sits alone on the previous line (e.g. "D.\n6").
        if lines and _PAGE_NO.match(lines[0]):
            lines.pop(0)
        if len(lines) > 1 and _PAGE_NO.match(lines[-1]) and not _ENDS_WITH_MARKER.search(lines[-2].strip()):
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


def parse_objectives(text):
    if len(text) > 300000:
        raise ValueError('PDF text exceeds the supported size.')
    text = _normalise(text)
    key = {}
    head = _KEY_HEAD.search(text)
    if head:
        key_text, text = text[head.end():], text[:head.start()]
        for number, letter in _KEY_PAIR.findall(key_text):
            number = str(int(number))
            if number in key and key[number] != letter.lower():
                raise ValueError(f'The answer key gives two different answers for question {number}.')
            key[number] = letter.lower()
        if not key:
            raise ValueError('The answer key section was found but no answers could be read. '
                             'Write it as "1. B" (one per line) or "1-B, 2-C".')

    heads, last = [], 0
    for h in _HEAD.finditer(text):
        n = int(h.group(1))
        # Accept only increasing numbers so a stray "3)" inside a question is not a new question.
        if n > last:
            heads.append(h)
            last = n
    if not 1 <= len(heads) <= 100:
        raise ValueError('Use 1–100 numbered objective questions (e.g. "1. What is ...?"), each beginning on a new line.')

    questions, seen = [], set()
    for i, h in enumerate(heads):
        number = str(int(h.group(1)))
        seen.add(number)
        chunk = text[h.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)].strip()
        answer = key.get(number)
        inline = list(_INLINE.finditer(chunk))
        if inline:
            given = inline[-1].group(1).lower()
            if answer and given != answer:
                raise ValueError(f'Question {number}: the inline answer ({given.upper()}) and the answer key '
                                 f'({answer.upper()}) disagree.')
            answer = given
            for m in reversed(inline):
                chunk = chunk[:m.start()] + chunk[m.end():]
            chunk = chunk.strip()
        matches = _options(chunk)
        letters = [l for l, _ in matches]
        if letters not in [list('abcd'), list('abcde')]:
            got = ', '.join(l.upper() for l in letters) or 'none'
            raise ValueError(f'Question {number}: provide clear options A–D or A–E, in order (found: {got}).')
        stem = chunk[:matches[0][1].start()].strip()
        options = {l: re.sub(r'\s*\n\s*', ' ', chunk[m.end():matches[j + 1][1].start() if j + 1 < len(matches) else len(chunk)]).strip()
                   for j, (l, m) in enumerate(matches)}
        stem = re.sub(r'[ ]*\n[ ]*', ' ', stem)
        if len(stem) < 3 or any(not v for v in options.values()):
            raise ValueError(f'Question {number}: question or option is blank.')
        if answer and answer not in options:
            raise ValueError(f'Question {number}: answer {answer.upper()} is not one of its options.')
        questions.append({'id': f'q{number}', 'text': stem, 'options': options, 'correctAnswer': answer or '',
                          'explanation': 'Answer supplied in the teacher’s PDF.' if answer else '',
                          'needs_review': not bool(answer), 'key_source': 'teacher_pdf' if answer else 'pending',
                          'max_marks': 1})
    missing = sorted(set(key) - seen, key=int)
    if missing:
        raise ValueError(f'The answer key refers to questions that were not found: {", ".join(missing[:10])}.')
    return questions
