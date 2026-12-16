# Admin-flow

Tilbage til [README](../README.md) | Se også [Statusmodel](status-model.md)

Denne side beskriver de vigtigste admin-flows i den rækkefølge de typisk bruges.

## 1. Log ind

Admin logger ind via `/login` og lander derefter på `/admin/addresses`.

Vigtige admin-sider i navigationen:

- `/admin/status`
- `/admin/addresses`
- `/admin/addresses/map`
- `/admin/appointments`
- `/admin/planning`
- `/admin/availability`
- `/admin/letters/template`
- `/admin/messages`
- `/admin/inventory`
- `/admin/users`
- `/admin/street-priority`
- `/admin/import/completed`
- `/admin/import/register`
- `/admin/missing-photos`

## 2. Opret eller importer adresser

Admin arbejder normalt først med adresser.

Muligheder:

- opret adresser manuelt
- importer adresser via adresseimport
- rediger adresseoplysninger
- geokod koordinater til kortvisning
- upload fotos på adressen
- registrer unavailable-perioder

Adresseoversigten kan filtreres på status og bruges som den centrale driftsliste.

## 3. Opret arbejdsdage for VVS

Før planlægning skal der være arbejdsdage i systemet.

Det sker i `/admin/availability`.

Her opretter admin:

- VVS-bruger
- dato
- starttid
- sluttid
- eventuel note

Arbejdsdagene bruges senere af statusdashboardet og planlægningen.
Planlægningen opretter hele 30-minutters slots inden for den registrerede
arbejdsdag mellem 06:00 og 20:00. Standardvalget er 08:00-16:00, men en
forlængelse fra 16:00 til 16:30 giver eksempelvis én ekstra mulighed.

## 4. Planlæg adresser automatisk

Auto-planlægning findes i `/admin/planning`.

Flowet er:

1. vælg en dato med eksisterende arbejdsdage
2. klik preview
3. gennemgå planlagte adresser og oversprungne adresser
4. juster eventuelt adresse-rækkefølge
5. commit planen

Vigtige regler:

- preview gemmer ikke noget i databasen
- commit opretter `SCHEDULED`-aftaler
- planlagte adresser reserverer hver én måler, indtil status ændres
- unavailable-perioder respekteres
- blokerede adresser og buffer-adresser holdes ude af normal planlægning
- en aftale, der markeres som skiftet før den planlagte dato, frigiver sit oprindelige slot

## 5. Planlæg manuelt

Hvis auto-planlægning ikke er nok, kan admin bruge `/admin/planning/manual`.

Her vælger admin:

- dato
- adresse
- VVS-bruger
- starttid

Manuel planlægning er nyttig til undtagelser, ombookinger og enkelte restadresser.

## 6. Send breve og informer beboere

Breve styres fra `/admin/letters/template`.

Admin kan:

- redigere brevskabelon
- uploade logo
- slå beboerlink/QR til eller fra
- generere PDF for en enkelt adresse
- generere batch-PDF for planlagte adresser

Når brev genereres for en relevant aftale, bruges planlagt dato og tidsvindue i outputtet.

Breve er knyttet til planlagte og informerede aftaler og indgår i det samlede statusflow.

## 7. Behandl beboersvar og beskeder

Beboerlink peger på resident-flowet, men admin følger op fra `/admin/messages` og adresseoversigten.

Typiske resultater:

- beboer oplyser eller opdaterer placering af målerbrønd
- beboer bekræfter tidspunkt eller anmoder om en ny dato
- beboer sender en besked uden at ændre de øvrige svar

Formularen har én **Send svar**-knap. Målerbrønd, tidssvar og besked gemmes samlet
som én henvendelse i admins indbakke og udløser én push-hændelse. Admin kan stadig
filtrere det samlede svar efter de enkelte svartyper og flytte det mellem mapper.
Telefon **eller** e-mail er påkrævet ved beskeder/spørgsmål og ønsker om en anden
tid eller dag. Målerbrønd og en ren bekræftelse af tidspunkt kan sendes uden kontakt.
Kontaktoplysninger gemmes på både henvendelsen og adressen; admin ser de oplysninger,
som blev angivet ved afsendelsen. Tomme felter sletter ikke eksisterende kontakt.
Gentaget afsendelse af samme formular opretter ikke flere henvendelser. Et bevidst
nyt svar gemmes fortsat som en ny historikpost. Valideringsfejl bevarer de indtastede svar.

En anmodning om ny dato kan føre til status `NEEDS_RESCHEDULE`.
Beboerlinket forbliver tilknyttet den konkrete aftale, så beboeren kan se og
opdatere sine seneste svar. Hver ændring gemmes som en ny historikpost.

Supportmail, telefon og telefontid konfigureres på `/admin/settings` og vises på
fejlsiden, hvis et beboerlink ikke kan findes.

## 8. Følg op på opgaver

Admin kan se og redigere opgaver i `/admin/appointments`.

Her kan admin blandt andet:

- redigere opgaver inline
- oprette manuelle opgaver
- markere direkte som `Skiftet`, `Ikke hjemme` eller `Fejl ved måler` fra dagslisten
- markere alle resterende planlagte/informerede opgaver på dagen som `Skiftet` samlet
- registrere meterdata
- uploade fotos
- afslutte sager

Fra adressens detaljeside kan admin vælge **Registrér målerskift**, VVS og
faktisk skiftedato samt eventuelle målernumre. Det virker også for **Ikke planlagt**
og **Behov for ny dato**, fx når VVS reparerer en stophane og samtidig skifter måleren.
En eksisterende måleraftale genbruges, og dens planlagte dato bevares. Hvis der
ikke findes en måleraftale, oprettes en registrering uden krav om forudgående
planlægning eller arbejdsdag. Status bliver **Skiftet**, og adresseblokeringen fjernes.

På dagslisten kan admin registrere skift direkte under **Behov for ny dato**.
En manuel VVS-opgave med adresse har et link til adressens registrering.
VVS kan bruge **Skiftet** under **Fejl ved måler** eller **Måler også skiftet** på
sin egen manuelle opgave med adresse. Sidstnævnte registrerer målerskiftet separat;
reparationsopgaven afsluttes fortsat med **Udført**. VVS-knapperne bruger dags dato.

Registreringen bruger én fysisk måler pr. adresse. Hvis adressen har en reservation,
erstattes den af forbruget. Ellers kræves en disponibel måler. Gentagne indsendelser,
afslutning og senere foto-upload bruger ikke en ekstra måler.

Når faktisk skiftedato afviger fra den oprindelige plan, vises og tælles
målerskiftet kun på skiftedagen i dagslister, VVS-kort og arbejdsdagsstatistik.
Det oprindelige tidspunkt bliver ledigt, også hvis sagen efterfølgende afsluttes.
Den oprindelige plandato bevares under **Målerskift og planhistorik** på adressen.

Separate, uafsluttede måleraftaler på samme adresse fra skiftedagen og frem
markeres automatisk **Bortfaldet – måler allerede skiftet** (`CANCELLED`).
En reservation på en fremtidig aftale for samme adresse kan bruges, også når
det disponible lager er tomt. Manuelle reparationsopgaver
bevares. Bortfaldne aftaler kan ikke genåbnes fra gamle handlingslinks, og
beboerlinket forklarer, at det planlagte besøg er bortfaldet.
Migration `0032` retter også eksisterende aftaler efter samme regler.

### Lager og optælling

På `/admin/inventory` vises det fysiske lager, aktive reservationer, disponibelt
lager og forventet restlager efter ét skift pr. adresse. **Ikke hjemme** og
**Behov for ny dato** frigør reservationen. Genplanlægning reserverer igen.

Ved overgang: Kontrollér, at indkøb og justeringer dækker samme periode som
målerskiftene. Importerede skift og registerafslutninger tæller også, højst én
gang pr. adresse. Gamle reservations- og frigivelsesposter bevares, men indgår
ikke i saldoen. Ingen ny databasemigrering er nødvendig.

Hvis saldoen afviger fra en fysisk optælling, vælg **Afstem lager**. Angiv alle
ubrugte målere, også dem der er reserveret, og skriv årsagen. Kun forskellen
bogføres. Hvis det fysiske lager er ændret siden visningen, skal du kontrollere
optællingen igen. **Juster lager** bruges fortsat til enkeltstående fratræk.

VVS har tilsvarende et separat arbejdsflow i `/vvs/tasks`.
VVS kan markere en opgave som skiftet uden først at uploade fotos. Manglende
eller ufuldstændige fotos markeres på opgaven og vises på admins side
`/admin/missing-photos`.

## 9. Eksporter projektdata eller importer færdige sager

### Projektafslutning

Under **Opsætning** i adminmenuen kan du vælge:

- **Projekteksport og import → Hent projektdata som CSV**: Én række pr. adresse med kontaktoplysninger, målerbrønd og placering, status, seneste skiftedato, VVS og målernumre. Filen er semikolonsepareret og inkluderer også adresser uden registreret skift.
- **Hent ZIP med CSV og billeder**: Henter direkte et arkiv med `completed.csv` og tilhørende billeder for skiftede og afsluttede aftaler.

### Import af skiftet

Route: `/admin/import/completed`

Bruges til at importere sager der er udført, inklusive dato, VVS-navn og eventuelle fotos.

Importen kan også:

- oprette manglende arbejdsdage for VVS
- importere foto-stier fra ZIP

### Import af afsluttet

Route: `/admin/import/register`

Bruges til at markere adresser som afsluttede ud fra registerdata og nyt måler-nummer.

Importen:

- opdaterer nyt måler-nummer på adressen
- sætter `register_closed = true`
- sætter seneste aftale til `CLOSED`, hvis den findes

## 10. Mangler fotos

Side: `/admin/missing-photos`

Denne side bruges til at finde adresser som ser færdige ud i drift, men mangler billeder.

Det er nyttigt som kvalitetssikring efter import eller VVS-arbejde.

## 11. Lager og brugere

Admin vedligeholder også:

- lager i `/admin/inventory`
- brugere i `/admin/users`
- vejprioritet i `/admin/street-priority`

Lageret påvirkes af planlægning, målerskift uden reservation, frigivelse ved ny tid og manuelle justeringer.

## 12. Følg status på dashboardet

Dashboardet på `/admin/status` er adminens overblik.

Det bruges til at svare på:

- hvor mange adresser er planlagt eller informeret
- hvor mange er skiftet eller afsluttet
- hvor mange kræver ny dato
- hvor mange beskeder er kommet ind
- hvordan går det pr. arbejdsdag
- hvilke veje mangler stadig arbejde

Se [Statusmodel](status-model.md) for de præcise beregningsregler.
