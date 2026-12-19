"""Sample data for testing. All names and contents are invented."""
import random
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from ocr.models import Doctype, Document, Folder, Person, Status, Tag

# document type: (titles, lines, tags)
DOCTYPES = {
    'Rechnung': (
        ['Rechnung Büromaterial', 'Rechnung Druckerpatronen', 'Rechnung Reinigung', 'Rechnung Schulbücher',
         'Rechnung Wartung Aufzug', 'Rechnung Möbel'],
        ['Für unsere Lieferung berechnen wir Ihnen {amount}.', 'Bitte überweisen Sie den Betrag innerhalb von 14 Tagen.'],
        ['Buchhaltung', 'Büromaterial', 'Haushalt', 'Zahlung offen', 'Bezahlt', 'Lieferant', 'Steuer']),
    'Angebot': (
        ['Angebot Netzwerkausbau', 'Angebot Tablets', 'Angebot Malerarbeiten', 'Angebot Beamer', 'Angebot Küche'],
        ['Gerne bieten wir Ihnen die Leistung für {amount} an.', 'Das Angebot ist 30 Tage gültig.'],
        ['Beschaffung', 'Ausschreibung', 'Lieferant', 'Budget', 'Vergleich nötig']),
    'Vertrag': (
        ['Mietvertrag Kopierer', 'Wartungsvertrag Heizung', 'Vertrag Internetanschluss', 'Rahmenvertrag Catering'],
        ['Der Vertrag beginnt zum nächsten Monatsersten.', 'Die Kündigungsfrist beträgt drei Monate.',
         'Das monatliche Entgelt beträgt {amount}.'],
        ['Recht', 'Laufzeit prüfen', 'Unterschrift nötig', 'Original im Ordner', 'Lieferant', 'Wartung']),
    'Kündigung': (
        ['Kündigung Zeitschriftenabo', 'Kündigung Mobilfunkvertrag', 'Kündigung Softwarelizenz'],
        ['Hiermit kündigen wir den Vertrag fristgerecht.', 'Bitte bestätigen Sie den Eingang schriftlich.'],
        ['Recht', 'Frist', 'Bestätigung fehlt', 'Lizenz']),
    'Mahnung': (
        ['Zahlungserinnerung', 'Erste Mahnung', 'Zweite Mahnung'],
        ['Der Betrag von {amount} ist noch offen.', 'Sollten Sie bereits bezahlt haben, ist dieses Schreiben hinfällig.'],
        ['Buchhaltung', 'Dringend', 'Zahlung offen', 'Frist']),
    'Lieferschein': (
        ['Lieferschein Laptops', 'Lieferschein Papier', 'Lieferschein Laborbedarf', 'Lieferschein Sportgeräte'],
        ['Wir liefern Ihnen die bestellten Artikel vollständig.', 'Bitte prüfen Sie die Ware bei der Annahme.'],
        ['Beschaffung', 'Inventar', 'Lieferant', 'Geprüft', 'Hardware']),
    'Protokoll': (
        ['Protokoll Teamsitzung', 'Protokoll Gesamtkonferenz', 'Protokoll Elternabend', 'Protokoll Steuergruppe'],
        ['Die Tagesordnung wird einstimmig angenommen.', 'Die nächste Sitzung findet in vier Wochen statt.'],
        ['Sitzung', 'Beschluss', 'Konferenz', 'Intern', 'Verteiler', 'Eltern']),
    'Zeugnis': (
        ['Halbjahreszeugnis', 'Abschlusszeugnis', 'Arbeitszeugnis', 'Praktikumszeugnis'],
        ['Die Leistungen waren durchgehend gut.', 'Wir wünschen für die Zukunft alles Gute.'],
        ['Vertraulich', 'Personal', 'Schüler', 'Kopie', 'Praktikum']),
    'Bescheinigung': (
        ['Schulbescheinigung', 'Teilnahmebescheinigung', 'Verdienstbescheinigung', 'Impfbescheinigung'],
        ['Hiermit bescheinigen wir die Richtigkeit der Angaben.'],
        ['Kopie', 'Schüler', 'Personal', 'Gesundheit', 'Datenschutz']),
    'Antrag': (
        ['Urlaubsantrag', 'Antrag auf Beurlaubung', 'Förderantrag', 'Antrag auf Kostenübernahme'],
        ['Hiermit beantrage ich die Genehmigung.', 'Die beantragte Summe beträgt {amount}.'],
        ['Genehmigung nötig', 'Frist', 'Förderung', 'Personal', 'Eltern']),
    'Bescheid': (
        ['Bescheid Fördermittel', 'Gebührenbescheid', 'Bescheid Bauamt'],
        ['Auf Ihren Antrag ergeht folgender Bescheid.', 'Gegen den Bescheid kann Widerspruch eingelegt werden.'],
        ['Behörde', 'Frist', 'Förderung', 'Recht', 'Original im Ordner']),
    'Versicherung': (
        ['Schadensmeldung Wasserschaden', 'Police Elektronikversicherung', 'Unfallanzeige'],
        ['Die Versicherungssumme beträgt {amount}.', 'Bitte reichen Sie alle Belege ein.'],
        ['Schaden', 'Gesundheit', 'Gebäude', 'Laufzeit prüfen']),
    'Handbuch': (
        ['Anleitung Telefonanlage', 'Handbuch Drucker', 'Anleitung Passwort zurücksetzen', 'Handbuch Alarmanlage'],
        ['Lesen Sie die Anleitung vor der Inbetriebnahme.', 'Halten Sie die Taste fünf Sekunden gedrückt.'],
        ['IT', 'Hardware', 'Netzwerk', 'Software', 'Schulung', 'Sicherheit']),
    'Prüfbericht': (
        ['Prüfbericht Brandschutz', 'Prüfbericht Elektrogeräte', 'Prüfbericht Spielplatz'],
        ['Es wurden keine wesentlichen Mängel festgestellt.', 'Die nächste Prüfung ist in zwölf Monaten fällig.'],
        ['Brandschutz', 'Gebäude', 'Sicherheit', 'Wartung', 'Geprüft', 'Jährlich']),
    'Einladung': (
        ['Einladung Sommerfest', 'Einladung Tag der offenen Tür', 'Einladung Fortbildung'],
        ['Wir laden Sie herzlich ein.', 'Bitte geben Sie uns bis Ende des Monats Bescheid.'],
        ['Veranstaltung', 'Eltern', 'Öffentlichkeit', 'Fortbildung', 'Verteiler']),
    'Elternbrief': (
        ['Elternbrief Schuljahresbeginn', 'Elternbrief Klassenfahrt', 'Elternbrief Ferienbetreuung'],
        ['Liebe Eltern, wir möchten Sie über die nächsten Termine informieren.'],
        ['Eltern', 'Schüler', 'Klassenfahrt', 'Ferien', 'Verteiler']),
    'Reisekosten': (
        ['Reisekostenabrechnung Tagung', 'Reisekostenabrechnung Klassenfahrt', 'Fahrtkosten Fortbildung'],
        ['Erstattet werden insgesamt {amount}.', 'Die Belege liegen bei.'],
        ['Buchhaltung', 'Belege fehlen', 'Fortbildung', 'Klassenfahrt', 'Personal']),
    'Bewerbung': (
        ['Bewerbung Sekretariat', 'Bewerbung Hausmeister', 'Bewerbung Praktikum'],
        ['Mit großem Interesse habe ich Ihre Ausschreibung gelesen.', 'Über ein Gespräch freue ich mich.'],
        ['Personal', 'Vertraulich', 'Datenschutz', 'Praktikum', 'Rückmeldung nötig']),
    'Bauplan': (
        ['Grundriss Erdgeschoss', 'Lageplan Parkplatz', 'Plan Serverraum'],
        ['Maßstab 1:100, alle Maße sind am Bau zu prüfen.'],
        ['Gebäude', 'Archivieren', 'Netzwerk', 'Brandschutz', 'Original im Ordner']),
    'Inventarliste': (
        ['Inventarliste Computerraum', 'Inventarliste Bibliothek', 'Inventarliste Werkraum'],
        ['Der Bestand wurde gezählt und ist vollständig.', 'Der Gesamtwert beträgt {amount}.'],
        ['Inventar', 'Hardware', 'Bibliothek', 'Jährlich', 'Geprüft']),
    'Kontoauszug': (
        ['Kontoauszug Girokonto', 'Kontoauszug Förderverein'],
        ['Der neue Kontostand beträgt {amount}.'],
        ['Buchhaltung', 'Förderverein', 'Steuer', 'Vertraulich', 'Monatlich']),
    'Spendenquittung': (
        ['Spendenquittung Förderverein', 'Spendenquittung Schulgarten'],
        ['Wir bestätigen den Eingang Ihrer Spende von {amount}.'],
        ['Förderverein', 'Steuer', 'Schulgarten', 'Kopie']),
    'Dienstanweisung': (
        ['Dienstanweisung Datenschutz', 'Dienstanweisung Homeoffice', 'Dienstanweisung Schlüssel'],
        ['Die Regelung gilt ab sofort für alle Beschäftigten.'],
        ['Intern', 'Datenschutz', 'Homeoffice', 'Personal', 'Verteiler', 'Schlüssel']),
    'Sonstiges': (
        ['Notiz Telefonat', 'Scan ohne Titel', 'Merkzettel'],
        ['Bitte bei Gelegenheit einordnen.'],
        ['Unsortiert', 'Rückruf', 'Später lesen', 'Archivieren']),
}

# added to documents of every type
GENERAL_TAGS = [
    'Wichtig', 'Dringend', 'Erledigen', 'Nachfragen', 'Per E-Mail', 'Per Post', 'Fax', 'Entwurf', 'Endfassung',
    'Duplikat', 'Privat', 'Projekt Altbau', 'Projekt Digitalisierung', 'Projekt Mensa', 'Standort Nord',
    'Standort Süd', 'Standort Mitte', '1. Quartal', '2. Quartal', '3. Quartal', '4. Quartal', 'Schulleitung',
    'Sekretariat', 'Hausmeister', 'Mensa', 'Sport', 'Musik', 'Physik', 'Chemie', 'Übersetzung']

# document type: folder and subfolders, {year} is the year of the document
FOLDERS = {
    'Rechnung': 'Finanzen/Rechnungen/{year}',
    'Mahnung': 'Finanzen/Mahnungen',
    'Kontoauszug': 'Finanzen/Kontoauszüge/{year}',
    'Spendenquittung': 'Finanzen/Spenden',
    'Reisekosten': 'Finanzen/Reisekosten',
    'Angebot': 'Einkauf/Angebote',
    'Lieferschein': 'Einkauf/Lieferscheine',
    'Vertrag': 'Verwaltung/Verträge',
    'Kündigung': 'Verwaltung/Verträge/Kündigungen',
    'Bescheid': 'Verwaltung/Bescheide',
    'Versicherung': 'Verwaltung/Versicherungen',
    'Dienstanweisung': 'Verwaltung/Dienstanweisungen',
    'Bewerbung': 'Personal/Bewerbungen',
    'Zeugnis': 'Personal/Zeugnisse',
    'Antrag': 'Personal/Anträge',
    'Protokoll': 'Schule/Protokolle',
    'Bescheinigung': 'Schule/Bescheinigungen',
    'Elternbrief': 'Schule/Eltern',
    'Einladung': 'Schule/Veranstaltungen',
    'Handbuch': 'Gebäude und Technik/Handbücher',
    'Prüfbericht': 'Gebäude und Technik/Prüfberichte',
    'Bauplan': 'Gebäude und Technik/Pläne',
    'Inventarliste': 'Gebäude und Technik/Inventar',
}

FIRST_NAMES = [
    'Anna', 'Ayşe', 'Bernd', 'Björn', 'Carla', 'Claudia', 'Daniel', 'Dörte', 'Elif', 'Emil', 'Fatma', 'Frank',
    'Greta', 'Günter', 'Hanna', 'Henrik', 'Ines', 'Jörg', 'Jule', 'Karim', 'Katrin', 'Lars', 'Leonie', 'Małgorzata',
    'Markus', 'Mehmet', 'Nina', 'Noah', 'Olga', 'Paul', 'Petra', 'Rainer', 'Renée', 'Sabine', 'Sören', 'Tanja',
    'Thomas', 'Uwe', 'Vera', 'Yusuf']
LAST_NAMES = [
    'Albrecht', 'Arslan', 'Bäcker', 'Becker', 'Böhm', 'Brandt', 'Çelik', 'Dietrich', 'Engel', 'Fischer', 'Förster',
    'Graf', 'Groß', 'Günther', 'Hartmann', 'Hoffmann', 'Jäger', 'Jansen', 'Kaya', 'Keller', 'Klein', 'Köhler',
    'König', 'Kowalski', 'Krüger', 'Lange', 'Lehmann', 'Maier', 'Meyer', 'Möller', 'Müller', 'Neumann', 'Nowak',
    'Öztürk', 'Peters', 'Pohl', 'Richter', 'Roth', 'Schäfer', 'Schmidt', 'Schmitt', 'Schröder', 'Schulz', 'Seidel',
    'Sommer', 'Strauß', 'Vogel', 'Wagner', 'Weber', 'Weiß', 'Winkler', 'Wolf', 'Yılmaz', 'Ziegler']
COMPANIES = [
    'Beispiel Bürobedarf GmbH', 'Muster Möbel AG', 'Musterstadt Stadtwerke', 'Bauamt Musterstadt',
    'Fiktiv IT-Systeme GmbH', 'Beispiel Versicherung AG', 'Druckerei Mustermann', 'Catering Beispielküche',
    'Reinigung Blitzmuster', 'Elektro Beispiel & Söhne', 'Förderverein Musterschule', 'Musterverlag',
    'Beispielbank Musterstadt', 'Heizungsbau Exempel', 'Malerbetrieb Farbmuster']
NOTES = [
    'Bitte bis Ende der Woche prüfen.', 'Rückfrage beim Sekretariat läuft.', 'Original liegt im Schrank.',
    'Per E-Mail weitergeleitet.\nAntwort steht noch aus.', 'Betrag stimmt nicht mit der Bestellung überein.',
    'Nur zur Information.']


def make_pdf(title, lines):
    """One page with real text, so that search and text recognition work."""
    def show(text, font, size, y):
        # cp1252 is the WinAnsiEncoding of PDF, it lacks these letters of the names
        data = text.translate(str.maketrans('łış', 'lis')).encode('cp1252')
        for character in (b'\\', b'(', b')'):
            data = data.replace(character, b'\\' + character)
        return b'BT /%s %d Tf 60 %d Td (%s) Tj ET\n' % (font, size, y, data)

    content = show(title, b'F2', 20, 760)
    for number, line in enumerate(lines):
        content += show(line, b'F1', 11, 720 - 20 * number)
    font = b'<< /Type /Font /Subtype /Type1 /BaseFont /%s /Encoding /WinAnsiEncoding >>'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R'
        b' /Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >>',
        b'<< /Length %d >>\nstream\n%sendstream' % (len(content), content),
        font % b'Helvetica',
        font % b'Helvetica-Bold',
    ]
    pdf = b'%PDF-1.4\n'
    offsets = []
    for number, data in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b'%d 0 obj\n%s\nendobj\n' % (number, data)
    xref = len(pdf)
    pdf += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objects) + 1)
    for offset in offsets:
        pdf += b'%010d 00000 n \n' % offset
    return pdf + b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objects) + 1, xref)


def get_folder(doctype, year):
    """The folder for a document, created if necessary. None if there is no suitable one."""
    folder = None
    for name in FOLDERS.get(doctype, '').format(year=year).split('/'):
        if name:
            folder = (Folder.objects.filter(name=name, parent=folder).first()
                      or Folder.objects.create(name=name, parent=folder))
    return folder


class Command(BaseCommand):
    help = 'Add invented documents, folders, tags, persons and document types for testing. Never use it with real data.'

    def add_arguments(self, parser):
        parser.add_argument('--documents', type=int, default=250)
        parser.add_argument('--persons', type=int, default=150)
        parser.add_argument('--owner', help='user name of the owner (default: the first administrator)')

    def handle(self, *args, **options):
        User = get_user_model()
        if options['owner']:
            owner = User.objects.filter(username=options['owner']).first()
        else:
            owner = User.objects.filter(is_superuser=True).order_by('pk').first()
        if owner is None:
            raise CommandError('User not found, create an administrator first or use --owner.')
        names = [f'{last}, {first}' for last in LAST_NAMES for first in FIRST_NAMES]
        if not 1 <= options['persons'] <= len(names):
            raise CommandError(f'--persons has to be between 1 and {len(names)}.')

        # the same persons every time, so that running it again only adds documents
        names = random.Random(1).sample(names, options['persons']) + COMPANIES
        documents = []
        try:
            with transaction.atomic():
                persons = [self.get(Person, 'person', name) for name in names]
                tags = {tag: self.get(Tag, 'tag', tag) for tag in sorted(
                    {tag for _, _, tags in DOCTYPES.values() for tag in tags} | set(GENERAL_TAGS))}
                doctypes = {name: self.get(Doctype, 'doctype', name) for name in DOCTYPES}
                statuses = list(Status.objects.filter(status__in=['Erledigt', 'Offen']))
                if not statuses:
                    raise CommandError('The default statuses are missing.')
                resubmission = Status.objects.filter(status='Wiedervorlage').first()
                for number in range(options['documents']):
                    self.create_document(number, documents, owner, persons, tags, doctypes, statuses, resubmission)
        except BaseException:
            # the database is rolled back, the files are not
            for document in documents:
                document.file.delete(save=False)
            raise
        self.stdout.write(
            f'{len(documents)} documents for {owner} created. Now there are {Tag.objects.count()} tags, '
            f'{Person.objects.count()} persons and {Doctype.objects.count()} document types.')

    def get(self, model, field, value):
        # the fields are not unique
        return model.objects.filter(**{field: value}).first() or model.objects.create(**{field: value})

    def create_document(self, number, documents, owner, persons, tags, doctypes, statuses, resubmission):
        today = timezone.localdate()
        doctype = random.choice(list(DOCTYPES))
        titles, lines, own_tags = DOCTYPES[doctype]
        person = random.choice(persons) if random.random() < 0.85 else None
        docdate = today - timedelta(days=random.randint(0, 4 * 365))
        title = f'{random.choice(titles)} {docdate:%m/%Y}'
        amount = f'{random.randint(15, 9000)},{random.randint(0, 99):02d} EUR'
        status, date = random.choice(statuses), None
        if resubmission and number % 8 == 0:
            # only a few are due, they are all shown in the sidebar
            status = resubmission
            date = today + timedelta(days=-3 if number in (0, 8, 16) else random.randint(7, 300))
        text = [
            f'Beispieldokument: {doctype}',
            f'Datum: {docdate:%d.%m.%Y}',
            f'Aktenzeichen: {docdate.year}-{random.randint(1000, 9999)}',
            *([f'Person: {person}'] if person else []),
            '', *[line.format(amount=amount) for line in lines],
            '', 'Dieses Dokument ist frei erfunden und dient nur zum Testen.']
        document = Document(
            owner=owner, name=title, status=status, doctype=doctypes[doctype], person=person, docdate=docdate,
            # some are left over to be sorted by hand
            folder=get_folder(doctype, docdate.year) if random.random() < 0.8 else None,
            resubmission=date, text='\n'.join([title, *text]),
            notes=random.choice(NOTES) if random.random() < 0.25 else '')
        if number % 25 == 24:
            document.deleted_at = timezone.now() - timedelta(days=random.randint(0, 60))
            document.deleted_by = owner
        filename = title.replace(' ', '_').replace('/', '-') + '.pdf'
        document.file.save(filename, ContentFile(make_pdf(title, text)), save=False)
        documents.append(document)
        document.save()
        chosen = random.sample(own_tags, random.randint(1, min(4, len(own_tags))))
        chosen += random.sample(GENERAL_TAGS, random.randint(0, 3))
        document.tags.set({tags[tag] for tag in chosen})
