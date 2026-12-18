import json
import os
from copy import deepcopy
from datetime import datetime
from enum import Enum

from slugify import slugify

from pony_express.service.grist import GristService
from pony_express.service.ponyexpress import generate_pdf_from_grist
from pony_express.service.utils import clean_text, get_date_from_timestamp, group_blocks

# Contrat Erasmus+ avec les experts invités (démarche 162163)
# Particularité : la table Etablissements donne ici l'organisme d'ACCUEIL (l'établissement qui invite).

# Accès au document Grist (même document que les autres mobilités)
GRIST_SERVER = os.environ["GRIST_SERVER"]
GRIST_TEAM_SITE = os.environ["GRIST_TEAM_SITE"]
GRIST_DOC_ID = os.environ["GRIST_DOC_ID"]
GRIST_PDF_COLUMN = None

# Template Typst
TEMPLATE_NAME = "contrat_expert_invite"
TEMPLATE_FILENAME = "contrat_expert_invite_template"
TEMPLATE_FOLDERNAME = "contrat_expert_invite"

# Tables OTP de la démarche « experts invités », reliées par le numéro de dossier
DEMARCHE = "162163"
GRIST_TABLE = os.environ.get("GRIST_TABLE_EXPERT", f"Demarche_{DEMARCHE}_champs")  # table principale
TABLE_ANNOTATIONS = f"Demarche_{DEMARCHE}_annotations"
TABLE_JOURS = f"Demarche_{DEMARCHE}_repetable_jour_d_activite"
TABLE_ETABLISSEMENTS = "Etablissements"
BLOCK_KEY = "dossier_number"  # numéro de dossier dans les tables de blocs
BLOCK_ORDER = "block_row_index"  # ordre des blocs


# =====================================================================
# RUBRIQUES : {paramètre du template Typst : colonne Grist}
# Un paramètre déclaré nulle part s'affiche « [donnée manquante] ».
# =====================================================================

# Table principale (table champs : une ligne par dossier)
PRINCIPALE = {
    "numero_dossier": "dossier_number",  # relie toutes les autres tables
    "etablissement": "votre_etablissement",  # valeur = ref_etab_DN -> organisme d'accueil
    "format_mobilite": "sous_quel_format_se_deroule_la_mobilite_expert_invite",
    "date_debut": "date_debut_activite_hors_jours_de_voyage",
    "date_fin": "date_fin_activite_hors_jours_de_voyage",
    # expert invité
    "expert_nom": "nom",
    "expert_prenom": "prenom",
    "expert_adresse": "adresse",
    "expert_ville": "ville",
    "expert_pays": "pays_nom",
    "expert_email": "adresse_electronique",
    "expert_telephone": "numero_de_telephone",
    "expert_qualifications": "qualifications",
    "methodologie": "methodologie",
    "objectifs": "objectifs",
}

# Tables jointes : une ligne par dossier
JOINTES = {
    TABLE_ANNOTATIONS: {
        "code_projet": "code_projet",
    },
}

# Pas d'autre bloc répétable que le calendrier
BLOCS = {}

# Calendrier : une ligne par jour (Jour 1, 2… dans l'ordre des blocs)
PLANNING = (TABLE_JOURS, {"matin": "matin", "apres_midi": "apres_midi"})

# Tables de référence : UNE ligne choisie pour le dossier
REFERENCES = {
    TABLE_ETABLISSEMENTS: {
        "lien": ("etablissement", "ref_etab_DN"),
        "champs": {
            "organisation_accueil_nom": "Nom_etablissement",
            "organisation_accueil_adresse": "Adresse",
            "signature_accueil_nom": "Nom_direction",
            "signature_accueil_prenom": "Prenom_direction",
        },
    },
}

# Valeurs identiques pour tous les dossiers
CONSTANTES = {
    "secteur": "Enseignement et formation professionnels",
    "signature_accueil_fonction": "Directeur·rice",
}

# Facultatifs : pas d'alerte « donnée manquante » dans check_mapping
OPTIONNELS = {"signature_accueil_prenom"}

# Calculés dans apply_data_transformation : duree, expert_premier_prenom, expert_adresse (complète), calendrier


# =====================================================================
# Construction automatique (rien à modifier ici pour le mapping)
# =====================================================================

def build_enum(name: str, principale: dict, jointes: dict) -> Enum:
    """Enum attendue par PonyExpress : nom = paramètre Typst, valeur = colonne ou "Table.colonne"."""
    members = dict(principale)
    for table, columns in jointes.items():
        for param, column in columns.items():
            if param in members:
                raise ValueError(f"Paramètre déclaré deux fois : {param}")
            members[param] = f"{table}.{column}"
    return Enum(name, members, module=__name__)


def build_extra_tables(blocs: dict) -> dict:
    """Colonnes attendues dans chaque table de blocs (contrôlées par check_mapping.py)."""
    tables = {}
    for table, columns in blocs.values():
        expected = tables.setdefault(table, [BLOCK_KEY, BLOCK_ORDER])
        for column in [columns] if isinstance(columns, str) else columns.values():
            if column not in expected:
                expected.append(column)
    return tables


def build_reference_tables(references: dict) -> dict:
    """Colonnes attendues dans chaque table de reference (controlees par check_mapping.py)."""
    tables = {}
    for table, ref in references.items():
        expected = list(dict.fromkeys(ref["champs"].values()))
        if ref["lien"] and ref["lien"][1] != "id" and ref["lien"][1] not in expected:
            expected.append(ref["lien"][1])
        tables[table] = expected
    return tables


STUDENT_DATA = build_enum("STUDENT_DATA", PRINCIPALE, JOINTES)
EXTRA_TABLES = build_extra_tables(BLOCS | {"calendrier": PLANNING})
EXTRA_TABLES.update(build_reference_tables(REFERENCES))


def should_be_exported(record: dict) -> bool:
    """True si la ligne doit produire un PDF (ajouter ici un filtre, ex : statut)."""
    return True


def name_pdf(record) -> str:
    return slugify(f"{record['expert_nom']}_{record['expert_prenom']}_{record['id']}_expert_invite")


def apply_data_transformation(data: dict) -> dict:
    transformed = deepcopy(data)
    set_date(transformed, "date_debut")
    set_date(transformed, "date_fin")
    set_duree(transformed, "duree", "date_debut", "date_fin")
    # adresse complète : adresse (texte ou JSON DN), ville, pays
    set_joined(transformed, "expert_adresse", [adresse_lisible(value(data, "expert_adresse")),
                                               value(data, "expert_ville"), value(data, "expert_pays")])
    # une puce par ligne saisie dans DN
    for key in ("methodologie", "objectifs"):
        set_list(transformed, key, value(data, key).split("\n"))
        if len(transformed.get(key, [])) == 1:
            transformed[key] = transformed[key][0]
    apply_references(transformed, data)
    # calendrier : (Jour n, matin, après-midi)
    table, colonnes = PLANNING
    jours = get_blocks(table, data.get("numero_dossier"))
    calendrier = [(f"Jour {i}", value(j, colonnes["matin"]), value(j, colonnes["apres_midi"]))
                  for i, j in enumerate(jours, start=1)]
    if calendrier:
        transformed["calendrier"] = calendrier
    else:
        transformed.pop("calendrier", None)
    transformed.update(CONSTANTES)
    transformed["expert_premier_prenom"] = premier_prenom(value(data, "expert_prenom"))
    # colonne vide dans Grist : [donnée manquante] plutôt qu'une case blanche
    for param in list(transformed):
        if param in STUDENT_DATA.__members__ and transformed[param] in ("", None):
            transformed.pop(param)
    return transformed


# =====================================================================
# Outils
# =====================================================================

_blocks_cache: dict[str, dict] = {}


def fetch_table(table: str) -> list[dict]:
    """Lit une table Grist entière (remplacée par check_mapping.py en mode hors-ligne)."""
    return GristService(GRIST_DOC_ID, GRIST_TEAM_SITE, GRIST_SERVER).get_table_records(
        table
    )


def get_blocks(table: str, dossier_number) -> list[dict]:
    """Blocs répétables d'un dossier, dans l'ordre. Chaque table n'est lue qu'une fois."""
    if table not in _blocks_cache:
        _blocks_cache[table] = group_blocks(fetch_table(table), BLOCK_KEY, BLOCK_ORDER)
    try:
        return _blocks_cache[table].get(int(dossier_number), [])
    except (TypeError, ValueError):
        return []


def premier_prenom(prenoms: str) -> str:
    """"Pauline, Marie, Gilda" -> "Pauline" (premier prenom seulement)."""
    return prenoms.split(",")[0].strip()


def value(row: dict, key: str) -> str:
    """Texte nettoyé ; "" si la colonne est vide ou introuvable."""
    text = clean_text(row.get(key))
    return "" if text.endswith(" is not in GRIST") else text


def set_date(data: dict, key: str) -> None:
    """Date au format jj.mm.aaaa ; si absente ou illisible : [donnée manquante]."""
    try:
        jour = datetime.strptime(get_date_from_timestamp(data[key]), "%d-%m-%y")
        data[key] = jour.strftime("%d.%m.%Y")
    except (KeyError, TypeError, ValueError):
        data.pop(key, None)


def set_duree(data: dict, key: str, debut: str, fin: str) -> None:
    """Durée en jours, bornes incluses (dates déjà passées par set_date) ; sinon [donnée manquante]."""
    try:
        jours = (datetime.strptime(data[fin], "%d.%m.%Y")
                 - datetime.strptime(data[debut], "%d.%m.%Y")).days + 1
    except (KeyError, TypeError, ValueError):
        data.pop(key, None)
        return
    if jours > 0:
        data[key] = f"{jours} jour{'s' if jours > 1 else ''}"
    else:
        data.pop(key, None)


def set_joined(data: dict, key: str, values: list, separator: str = ", ") -> None:
    """Assemble les valeurs renseignées ("Espagne, Madrid") ; si aucune : [donnée manquante]."""
    parts = [part for part in values if part]
    if parts:
        data[key] = separator.join(parts)
    else:
        data.pop(key, None)


def set_list(data: dict, key: str, values: list) -> None:
    """Liste de textes non vides ; si elle est vide : [donnée manquante]."""
    values = [clean_text(v) for v in values if clean_text(v)]
    if values:
        data[key] = values
    else:
        data.pop(key, None)


def set_people(
    data: dict, key: str, rows: list[dict], columns, required: str | None = None
) -> None:
    """
    Une fiche par ligne : {champ du template : colonne}.
    `columns` : un dictionnaire commun à toutes les lignes, ou une liste (un par ligne).
    Fiche ignorée si elle est vide (ou si le champ `required` est vide). Aucune fiche : [donnée manquante].
    """
    mappings = columns if isinstance(columns, list) else [columns] * len(rows)
    people = [
        {field: value(row, column) for field, column in mapping.items()}
        for row, mapping in zip(rows, mappings)
    ]
    people = [p for p in people if (p[required] if required else any(p.values()))]
    if people:
        data[key] = people
    else:
        data.pop(key, None)


_reference_cache: dict[str, list[dict]] = {}


def get_reference(table: str, lien, data: dict) -> dict | None:
    """Ligne de la table de reference correspondant au dossier (None si aucune ou ambigue)."""
    if table not in _reference_cache:
        _reference_cache[table] = fetch_table(table)
    rows = _reference_cache[table]
    if lien is None:
        return rows[0] if len(rows) == 1 else None
    param, column = lien
    wanted = value(data, param).casefold()
    if not wanted:
        return None
    matches = [r for r in rows if clean_text(r.get(column)).casefold() == wanted]
    return matches[0] if len(matches) == 1 else None


def apply_references(transformed: dict, data: dict) -> None:
    """Remplit les champs des tables de reference ; sans correspondance : [donnee manquante]."""
    for table, ref in REFERENCES.items():
        row = get_reference(table, ref["lien"], data) or {}
        for param, column in ref["champs"].items():
            text = value(row, column)
            if text:
                transformed[param] = text
            else:
                transformed.pop(param, None)


def is_true(row: dict, key: str) -> bool:
    """Case a cocher Grist : True, "true", "oui", 1..."""
    raw = row.get(key)
    if isinstance(raw, bool):
        return raw
    return value(row, key).lower() in ("true", "vrai", "oui", "yes", "1")


def adresse_lisible(texte: str) -> str:
    """Champ adresse de DN (JSON) -> « 44 Allées Charles de Fitte 31300 Toulouse » ; texte simple inchangé."""
    if not texte.startswith("{"):
        return texte
    try:
        adresse = json.loads(texte)
    except ValueError:
        return texte
    label = (adresse.get("address") or {}).get("label")
    if label:
        return label
    commune = adresse.get("commune") or {}
    return " ".join(x for x in (commune.get("postalCode"), commune.get("name")) if x)


if __name__ == "__main__":
    print("GENERATE CONTRATS EXPERTS INVITES")
    generate_pdf_from_grist(
        GRIST_DOC_ID,
        GRIST_TEAM_SITE,
        GRIST_TABLE,
        STUDENT_DATA,
        TEMPLATE_FOLDERNAME,
        TEMPLATE_FILENAME,
        TEMPLATE_NAME,
        should_be_exported,
        apply_data_transformation,
        name_pdf,
        GRIST_SERVER,
        GRIST_PDF_COLUMN,
    )
