"""Suggestions for archiving a file from the inbox: name, date and archive templates."""
import os
import re
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta

from .models import ArchiveTemplate, Person

MONTHS = {
    name: number
    for number, names in enumerate([
        'januar jänner january jan', 'februar feber february feb', 'märz maerz march mär mrz mar',
        'april apr', 'mai may', 'juni june jun', 'juli july jul', 'august aug', 'september sept sep',
        'oktober october okt oct', 'november nov', 'dezember december dez dec'], 1)
    for name in names.split()}

# the text recognition often adds spaces
DATE_PATTERNS = [
    re.compile(r'(?<!\d)(?<!\d[.,/-])(?P<day>\d{1,2})[ \t]?\.[ \t]?(?P<month>\d{1,2})[ \t]?\.[ \t]?'
               r'(?P<year>\d{4}|\d{2})(?!\d)(?![./]\d)'),
    re.compile(r'(?<!\d)(?<!\d[.,/-])(?P<day>\d{1,2})([/-])(?P<month>\d{1,2})\2(?P<year>\d{4})(?!\d)'),
    re.compile(r'(?<!\d)(?<!\d[.,/-])(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})(?!\d)'),
    re.compile(r'(?<!\d)(?P<day>\d{1,2})\.?[ \t]{0,2}(?P<month>[^\W\d_]{3,9})\.?[ \t]{0,2}(?P<year>\d{4})(?!\d)'),
]

# "datum" and what can stand in front of it, if it is the date of the document
DOCUMENT_DATES = {
    '', 'rechnungs', 'beleg', 'brief', 'bescheid', 'ausstellungs', 'erstellungs', 'schreibens', 'dokument',
    'dokumenten', 'druck', 'auftrags', 'bestell', 'vertrags', 'buchungs', 'angebots'}


def suggest_name(filename):
    name = os.path.splitext(filename)[0].replace('_', ' ')
    return ' '.join(name.split())


def creation_time(path):
    status = os.stat(path)
    if hasattr(status, 'st_birthtime'):
        timestamp = status.st_birthtime
    elif os.name == 'nt':
        timestamp = status.st_ctime
    else:
        # Linux: ctime also changes with the owner of the file, which the container sets at every start
        timestamp = min(status.st_mtime, status.st_ctime)
    return datetime.fromtimestamp(timestamp)


def parse_date(match):
    month = match['month']
    month = int(month) if month.isdecimal() else MONTHS.get(month.casefold())
    year = int(match['year'])
    if len(match['year']) == 2:
        year += 2000 if year < 70 else 1900
    if not month or not 1950 <= year <= 2100:
        return None
    try:
        return date(year, month, int(match['day']))
    except ValueError:
        return None


def rate_date(text, match, value, today):
    """Higher numbers are more likely the date of the document, None: certainly not."""
    original = text[max(0, match.start() - 60):match.start()]
    before, after = original.casefold(), text[match.end():match.end() + 12].casefold()
    if re.search(r'(\bgeb\.?|\bgeboren|geburtsdatum|geburtstag|\*)\s*(am|:)?\W{0,10}$', before):
        return None
    # at the top of the first page
    score = 3 * max(0, 1 - match.start() / 1500)
    label = re.search(r'(\w*?)-?datum\b\D{0,30}$', before)
    if label:
        score += 5 if label[1] in DOCUMENT_DATES else -3
    elif re.search(r'[^\W\d_][\w.)-]+,[ \t]?(den |dem |am )?$', original) or before.endswith('den '):
        score += 4  # Berlin, den 1.2.2026
    elif re.search(r'\b(ihre?|ihre[mnrs]|unsere?|unsere[mnrs])\b[^\n]{0,40}\b(vom|v\.)\s*$', before):
        score -= 3  # Ihr Schreiben vom 1.2.2026
    elif re.search(r'\bvom\s*$', before):
        score += 1
    elif re.search(r'\b(bis|fällig|zahlbar|frist|gültig|spätestens|ab|seit|zum|termin|abgabe|eintritt|lieferung|'
                   r'leistung|zeitraum|von|stand)\b[^\n\d]{0,25}$', before):
        score -= 3
    elif (not before or before.endswith('\n')) and (not after or after.startswith('\n')):
        score += 1
    # from ... to ...
    if re.match(r'\s*(-|–|bis\b)\s*\d', after) or re.search(r'\d\.?\s*(-|–)\s*$', before):
        score -= 3
    if value > today + timedelta(days=1):
        score -= 6
    elif value < today - timedelta(days=10 * 365):
        score -= 3
    elif value < today - timedelta(days=2 * 365):
        score -= 1
    return score


def date_label(text, match):
    """What the date means: the text in front of it, otherwise behind it in the same line."""
    line = text.rfind('\n', 0, match.start()) + 1
    start = max(line, match.start() - 40)
    label = text[start:match.start()]
    if start > line:
        # don't begin in the middle of a word
        label = '… ' + (label if text[start - 1].isspace() else re.sub(r'^\S*\s+', '', label))
    if not label.strip():
        # as in rate_date, it can also be in the line above
        above = re.search(r'\w*-?datum\b(?=\D{0,30}$)', text[max(0, match.start() - 60):match.start()], re.IGNORECASE)
        label = above[0] if above else text[match.end():match.end() + 40].partition('\n')[0]
    return ' '.join(label.split()).rstrip(' ,')


def find_dates(text, today):
    """Return all dates as (date, label), the most likely date of the document first.

    today is the day on which the file was created, later dates are unlikely.
    """
    candidates = []
    for pattern in DATE_PATTERNS:
        for match in pattern.finditer(text):
            value = parse_date(match)
            score = rate_date(text, match, value, today) if value else None
            if score is not None:
                candidates.append((score, match, value))
    numbers = Counter(value for _, _, value in candidates)
    candidates.sort(key=lambda c: (-c[0] - min(numbers[c[2]] - 1, 2) / 2, c[1].start()))
    dates = {}
    for _, match, value in candidates:
        if value not in dates:
            dates[value] = date_label(text, match)
    return list(dates.items())


def normalize(text):
    return unicodedata.normalize('NFKC', text).casefold()


def find_term(term, text):
    """Whole words, * stands for any letters. text has to be normalized."""
    words = [r'\w*'.join(re.escape(part) for part in re.split(r'\*+', word)) for word in normalize(term).split()]
    return re.search(r'(?<!\w)' + r'\s+'.join(words) + r'(?!\w)', text) is not None


def prepare(text):
    """The text as find_term and find_person need it."""
    text = normalize(text)
    # words which are divided at the end of a line
    return text + '\n' + re.sub(r'(?<=[^\W\d_])-[ \t]*\n[ \t]*(?=[^\W\d_])', '', text)


def name_words(person):
    return [word for word in re.split(r'[\s,*]+', normalize(person.person)) if word]


def find_person(person, text):
    """Also find "Lars Becker" if the name is stored as "Becker, Lars"."""
    # much faster than the regular expressions, there can be thousands of persons
    if not all(word in text for word in name_words(person)):
        return False
    names = [person.person]
    last_name, comma, first_name = person.person.partition(',')
    if comma and last_name.strip() and first_name.strip():
        names += [f'{first_name} {last_name}', f'{last_name} {first_name}']
    return any(find_term(name, text) for name in names if name.strip())


def find_persons(text):
    """All stored persons who are in the prepared text."""
    found = [person for person in Person.objects.order_by('person') if find_person(person, text)]
    # single words ("Becker", "Schule") often mean something else, so full names are preferred
    return [person for person in found if len(name_words(person)) > 1] or found


def matching_templates(text):
    """The templates whose conditions are met by the prepared text, the one with the most matches first.

    Sets found_persons to the persons of the conditions who are in the text.
    """
    matches = []
    templates = ArchiveTemplate.objects.select_related(
        'status', 'doctype', 'folder', 'person').prefetch_related('persons', 'tags')
    for template in templates:
        keywords, persons = template.keyword_list, list(template.persons.all())
        template.found_persons = [person for person in persons if find_person(person, text)]
        number = sum(find_term(keyword, text) for keyword in keywords) + len(template.found_persons)
        if number and (not template.match_all or number == len(keywords) + len(persons)):
            matches.append((-number, template.name.casefold(), template.pk, template))
    return [match[-1] for match in sorted(matches, key=lambda match: match[:-1])]


def apply_templates(templates):
    """The values for the form. The first template wins, only the tags are combined."""
    values = {}
    for template in templates:
        for field in ('status', 'doctype', 'folder', 'person'):
            value = getattr(template, f'{field}_id')
            if value:
                values.setdefault(field, value)
    if 'person' not in values:
        # without a fixed person: the one who was found, if it is clear
        found = {person.pk for template in templates for person in template.found_persons}
        if len(found) == 1:
            values['person'], = found
    tags = {tag.pk for template in templates for tag in template.tags.all()}
    if tags:
        values['tags'] = sorted(tags)
    return values


def suggest(text, created):
    """The suggestions for a file with this text, as JSON for the page."""
    dates = find_dates(text, created)
    prepared = prepare(text)
    templates = matching_templates(prepared)
    values = {'docdate': (dates[0][0] if dates else created).isoformat(), **apply_templates(templates)}
    persons = []
    if 'person' not in values:
        persons = find_persons(prepared)
        if len(persons) == 1:
            values['person'] = persons[0].pk
    return {
        'has_text': bool(text.strip()),
        'values': values,
        # the user can choose another one
        'dates': [{'date': value.isoformat(), 'label': label} for value, label in dates],
        'templates': [template.name for template in templates],
        # found independently of the templates, only a single one is suggested
        'persons': [person.person for person in persons],
    }
