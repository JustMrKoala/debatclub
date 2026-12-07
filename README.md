# Debatclub

Software voor een debatclub op school (of waar dan ook). Alles zit in **één bestand**: `debatclub.py`.
Het draait volledig lokaal op een (oude) laptop, zonder internet en zonder account.

* Leerlingen dienen via hun telefoon **stellingen** in. Een eerlijke wachtrij zorgt dat ieders stelling een keer aan de beurt komt: wie nog niets gedebatteerd heeft, gaat voor.
* Twee sprekers debatteren, ieder met een eigen **USB microfoon**. Wat ze zeggen verschijnt live op het scherm, herkend door **Whisper** op de laptop zelf.
* Geen twee microfoons? Gebruik de **laptopmicrofoon met volumeversterking**. De moderator geeft dan met toets 1 of 2 aan wie er praat.
* Het publiek kan vanaf de telefoon een **fact check** aanvragen (of op een zin tikken). Het debat staat stil tot de groep een unaniem besluit heeft.
* Na afloop staat er een **leesbaar verslag** (Markdown) in het archief, plus desgewenst een **opname** (WAV).
* Een **vast tijdstip** (bijvoorbeeld elke donderdag om 15:30 in de aula) staat op de startpagina.
* Er is bewust **geen ledensysteem**. Wil je komen, dan kom je.

## Starten met de exe (Windows, makkelijkst)

1. Download **Debatclub.exe** bij [Releases](../../releases/latest).
2. Zet hem in een eigen map, bijvoorbeeld `Documenten\Debatclub`. Naast de exe komen later de instellingen en het archief te staan.
3. Dubbelklik. Er opent een venster met de adressen en de site opent vanzelf in de browser.

Python is niet nodig. De eerste keer downloadt het programma het spraakmodel (ongeveer 150 MB, in de map `debatclub_data\modellen`). Daarna werkt alles offline.

Windows SmartScreen kan waarschuwen omdat de exe niet ondertekend is. Kies dan **Meer informatie** en **Toch uitvoeren**.

**Laptop zonder internet op school?** Start de exe eerst een keer thuis, zodat het model gedownload wordt. Kopieer daarna de hele map (exe plus `debatclub_data`) naar de schoollaptop.

## Starten met Python

Nodig: Python 3.9 of nieuwer ([python.org](https://www.python.org/downloads/), vink bij installeren "Add Python to PATH" aan).

```
python debatclub.py
```

De eerste keer installeert het programma zelf de benodigde pakketten (`numpy`, `sounddevice`, `faster-whisper`) en downloadt het het spraakmodel (ongeveer 150 MB). Daarna werkt alles offline.

## Adressen

In het venster staan de adressen:

* op de laptop zelf: `http://localhost:8080`
* op telefoons in hetzelfde wifi netwerk: bijvoorbeeld `http://192.168.1.23:8080`

Vraagt Windows om toegang tot het netwerk, kies dan **Toestaan** (privénetwerk), anders kunnen telefoons de site niet openen.

## Eigen naam en kleuren

Het programma heeft geen vaste branding. Ga naar **Beheer**, **Instellingen** en vul in:

* **Naam club** (bijvoorbeeld *Debatclub*)
* **School of organisatie** (mag leeg blijven)
* **Welkomsttekst** op de startpagina
* **Hoofdkleur** en **accentkleur** (ook het icoontje in het tabblad krijgt die kleuren)
* **Vaste dag, tijd en plek** van de debatten

Je kunt dit ook direct in `debatclub_config.json` zetten:

```json
{
  "club_naam": "Debatclub",
  "school": "Mijn School",
  "ondertitel": "Iedereen is welkom.",
  "kleuren": {"hoofd": "#1f2a5a", "accent": "#3d6df2"},
  "schema": {"dag": "donderdag", "tijd": "15:30", "duur_minuten": 45, "plek": "In de aula"}
}
```

## Een debat houden

1. Ga naar **Beheer** en log in met de pincode (standaard `1234`, verander hem bij Instellingen).
2. Kies de stelling (de eerste in de lijst is aan de beurt), vul de namen in en kies wie voor en wie tegen is.
3. Kies de microfoons:
   * **Twee USB microfoons**: kies voor spreker A en B elk een eigen microfoon.
   * **Een microfoon (laptop)**: kies de laptopmicrofoon en zet de versterking omhoog als hij zacht opneemt.
4. Klik op **Microfoons testen**, zeg iets en kijk of de meter beweegt en de tekst verschijnt. Wordt de meter rood, zet de versterking dan lager.
5. Vink eventueel **opnemen** aan (alleen als de sprekers dat goed vinden) en klik op **Start debat**.
6. Zet de pagina **Live** op een groot scherm of beamer. Het publiek opent dezelfde pagina op de telefoon.
7. Bij een fact check: bespreek het samen, typ de conclusie en kies *Klopt*, *Klopt niet* of *Geen unaniem besluit*. Het debat gaat daarna verder.
8. Klik op **Stop debat**. Het verslag staat daarna in het **Archief** (en in `debatclub_data/verslagen/`).

Sneltoetsen in Beheer tijdens een debat: `1` en `2` (wie praat er, bij een microfoon) en `p` (pauze).

## Tips voor een langzame laptop

* Kies bij Instellingen het Whisper model **tiny**: veel sneller, iets minder nauwkeurig. **base** (standaard) is de beste balans. Herstart daarna het programma.
* Sluit andere programma's (vooral de browser met veel tabbladen) op de laptop.
* Loopt de tekst achter, dan staat bij Status hoeveel fragmenten nog in de wachtrij staan. Niets gaat verloren: het verslag wordt pas gemaakt als alles verwerkt is.
* De laptop hoeft zelf de Live pagina niet te tonen; een telefoon of ander scherm kan dat ook.

## Twee microfoons tegelijk

Iedere spreker heeft een eigen microfoon. Omdat beide microfoons elkaar ook een beetje horen, telt geluid alleen als spraak van spreker A wanneer microfoon A duidelijk harder is dan microfoon B (instelbaar met `dominantie`). Zet de microfoons dus dicht bij de sprekers en een stukje uit elkaar.

Op Windows staat elke microfoon meerdere keren in de lijst (MME, WASAPI, DirectSound). Kies bij voorkeur de versie onder **MME**. Werkt die niet, probeer dan WASAPI.

## Instellingen

Bij de eerste start komt `debatclub_config.json` naast het programma te staan. Het meeste kun je in Beheer aanpassen. Extra instellingen in het bestand:

| Instelling | Betekenis |
|---|---|
| `server.poort` | Poort van de website (standaard 8080) |
| `whisper.model` | `tiny`, `base` of `small` |
| `whisper.threads` | Aantal CPU kernen voor Whisper (0 = automatisch) |
| `audio.drempel` | Minimale geluidssterkte voor spraak; past zich daarnaast zelf aan het ruisniveau aan |
| `audio.dominantie` | Hoeveel harder je eigen microfoon moet zijn dan de andere |
| `audio.stilte_sec` | Hoe lang stilte voordat een zin als klaar geldt |
| `audio.auto_versterking` | Maakt elk fragment even hard voordat Whisper het hoort |

## Opties

```
python debatclub.py --poort 8081        andere poort
python debatclub.py --microfoons        toon alle microfoons
python debatclub.py --zonder-audio      alleen de website, zonder spraakherkenning
python debatclub.py --zelftest          ingebouwde tests
```

## Waar staat alles?

Naast `debatclub.py` komt een map `debatclub_data/` met de database, de verslagen, de opnames en het spraakmodel. Wil je opnieuw beginnen, verwijder dan die map. Deze map gaat niet mee naar GitHub.

## Privacy

Alles blijft op de laptop: er wordt niets naar internet gestuurd (alleen het spraakmodel wordt eenmalig gedownload). Neem een debat alleen op als de sprekers dat goed vinden.

## Zelf de exe bouwen

Dubbelklik `bouw_exe.bat` (Python nodig). De exe komt in `dist\Debatclub.exe`.
Bij elke nieuwe release op GitHub bouwt GitHub de exe ook automatisch en zet hem bij de release.
