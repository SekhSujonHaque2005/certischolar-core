"""Official portals for reviewer-operated certificate checks."""

from .models import DocumentType


REVENUE_CERTIFICATES = frozenset({
    DocumentType.INCOME_CERTIFICATE, DocumentType.CASTE_CERTIFICATE, DocumentType.RESIDENCE_PROOF,
})

SOURCES = {
    "DIGILOCKER_NAD": {
        "name": "DigiLocker National Academic Depository",
        "officialUrl": "https://nad.digilocker.gov.in/Verifier",
        "jurisdiction": "india",
        "types": {DocumentType.MARKSHEET_10TH, DocumentType.MARKSHEET_12TH},
    },
    "DIGI_PUNJAB": {
        "name": "DiGi Punjab certificate verification",
        "officialUrl": "https://digi.punjab.gov.in/external-verification",
        "jurisdiction": "punjab",
        "types": REVENUE_CERTIFICATES,
    },
    "ASSAM_EDISTRICT": {
        "name": "Assam e-District approved certificate lookup",
        "officialUrl": "https://edistrict.assam.gov.in/eDistrict/",
        "jurisdiction": "assam",
        "types": {DocumentType.INCOME_CERTIFICATE, DocumentType.CASTE_CERTIFICATE},
    },
    "BIHAR_RTPS": {
        "name": "Bihar RTPS certificate verification",
        "officialUrl": "https://rtps.bihar.gov.in/dscertificateview/webcopy/verifyCertificates.aspx",
        "jurisdiction": "bihar",
        "types": REVENUE_CERTIFICATES,
    },
    "DELHI_EDISTRICT": {
        "name": "Delhi e-District certificate verification",
        "officialUrl": "https://edistrict.delhi.gov.in/Public/VerifyCertificate",
        "jurisdiction": "delhi",
        "types": REVENUE_CERTIFICATES,
    },
    "GOA_ONLINE": {
        "name": "Goa Online certificate verification",
        "officialUrl": "https://goaonline.gov.in/VerifyCertificate",
        "jurisdiction": "goa",
        "types": {DocumentType.INCOME_CERTIFICATE, DocumentType.RESIDENCE_PROOF},
    },
    "HIMSEVA": {
        "name": "Himachal Pradesh HimSeva certificate verification",
        "officialUrl": "https://himseva.hp.gov.in/pages/staticSite/verifyCertificate.xhtml",
        "jurisdiction": "himachal-pradesh",
        "types": REVENUE_CERTIFICATES,
    },
    "KERALA_EDISTRICT": {
        "name": "Kerala e-District certificate verification",
        "officialUrl": "https://edistrict.kerala.gov.in/openSearch.do?openStat=openSearch",
        "jurisdiction": "kerala",
        "types": REVENUE_CERTIFICATES,
    },
    "MAHARASHTRA_AAPLE_SARKAR": {
        "name": "Maharashtra Aaple Sarkar authenticated certificate lookup",
        "officialUrl": "https://aaplesarkar.mahaonline.gov.in/?hl=en-IN",
        "jurisdiction": "maharashtra",
        "types": REVENUE_CERTIFICATES,
    },
    "TAMIL_NADU_EDISTRICT": {
        "name": "Tamil Nadu e-District certificate verification",
        "officialUrl": "https://tnedistrict.tn.gov.in/eda/VerifyCerti.xhtml",
        "jurisdiction": "tamil-nadu",
        "types": REVENUE_CERTIFICATES,
    },
    "TELANGANA_MEESEVA": {
        "name": "Telangana MeeSeva income certificate lookup",
        "officialUrl": "https://ts.meeseva.telangana.gov.in/meeseva/home.htm",
        "jurisdiction": "telangana",
        "types": {DocumentType.INCOME_CERTIFICATE},
    },
    "UTTARAKHAND_APUNI_SARKAR": {
        "name": "Uttarakhand Apuni Sarkar certificate verification",
        "officialUrl": "https://eservices.uk.gov.in/",
        "jurisdiction": "uttarakhand",
        "types": REVENUE_CERTIFICATES,
    },
    "WEST_BENGAL_OSCAR": {
        "name": "West Bengal OSCAR caste certificate lookup",
        "officialUrl": "https://castcertificatewb.gov.in/searchapplication/viewcertificatedetails",
        "jurisdiction": "west-bengal",
        "types": {DocumentType.CASTE_CERTIFICATE},
    },
}
