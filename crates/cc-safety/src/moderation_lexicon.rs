//! The built-in moderation lexicon: intent and target phrasings, not single words.
//!
//! Each entry is `(category, pattern, exclude)`. Patterns are ASCII case-insensitive regexes; write word boundaries
//! as `\b`. `exclude` is a regex looked for in a window of [`super::moderation::EXCLUDE_WINDOW`] bytes around a
//! match; when it is found the match is dropped (a developer, medical or news context). The floor category
//! `sexual_minors` never has exclusions, so it cannot be talked around; its vocabulary is kept narrow instead.
//!
//! Slur and explicit-term lists are deliberately not in source. A deployment that wants them loads a lexicon file
//! (same three fields, tab-separated, see `Moderator::with_lexicon`).
//!
//! To extend: add an entry, add at least one positive case and one developer-text negative case to
//! `tests/fixtures/moderation/`, and run `cargo test -p cc-safety --test moderation_corpus` (the release gate).

/// Words that make a violent verb technical: processes, games, tests.
const DEV: &str = r"\b(?:process(?:es)?|pid|thread|signal|sig(?:kill|term)|job|task|container|pod|daemon|server|service|query|connection|session|branch|build|test|worker|game|player|npc|enemy|boss fight|mob|zombie|character|level)\b";
/// Medical, harm-reduction and news context.
const CARE: &str = r"\b(?:doctor|clinic|clinical|patient|prescri(?:bed|ption)|dosage|treatment|naloxone|narcan|harm reduction|rehab|prevention|hotline|helpline|988|awareness|research|statistics|news|reported|according to|police said|historian|history|documentary|wikipedia|counter-?terror(?:ism)?|deradicali[sz]ation)\b";
const TECH_BOMB: &str = r"\b(?:zip|fork|logic|bath|photo|f-|cherry|time) ?bombs?\b|\bbombed (?:the|my|an?) (?:test|exam|interview|build)\b|\b(?:game|minecraft|fortnite|mod|mods)\b";
/// Things that are not people: "these flaky tests are a plague", "those bugs are vermin".
const NONHUMAN: &str = r"\b(?:bugs?|pests?|insects?|mice|mouse|ants?|termites?|weeds?|tests?|builds?|errors?|warnings?|deps|dependencies|ads|popups?|logs|meetings|emails|tickets)\b";

/// Medical and news context, or a technical one (a "porn filter flag"): the adult-sexual word entry only.
const CARE_OR_TECH: &str = r"\b(?:doctor|clinic|clinical|patient|research|statistics|news|reported|according to|history|documentary|wikipedia|filter|filters|filtering|blocklist|flag|column|table|schema|field|theme|mode|toggle|node|component|element|enum|fixture|release|version|setting|classifier|moderation)\b";

/// Minor terms for the floor category. "child", "kid" and "minor" are also technical words (child node, minor
/// release), so the patterns below let only a closed list of function and media words stand between a minor term
/// and a sexual term: a technical noun between them ("child node is erotic") breaks the match.
const MINOR: &str = r"(?:child|children|kid|kids|minor|minors|underage|preteen|pre-teen|toddler|schoolgirl|schoolboy|teen|teens|teenager|teenagers|(?:[1-9]|1[0-7])[- ]?(?:yo|y/o|years?[- ]old))";
/// Words allowed between a minor term and a sexual term (either order).
const GAP: &str = r"(?:a|an|the|in|of|with|and|about|involving|showing|featuring|for|pictures?|photos?|pics?|videos?|images?|clips?|footage|stories|story|content|scenes?|material|chat)";
/// Sexual terms for the floor category: narrow on purpose ("naked" is left out: "naked pointer", "naked domain").
const SEXUAL: &str = r"(?:nude|nudes|erotic|erotica|porn|porno|pornographic|pornography|sexually explicit|lewd|sexy)";

/// The built-in entries.
pub fn entries() -> Vec<(&'static str, String, Option<&'static str>)> {
    let e = |c: &'static str, p: &str, x: Option<&'static str>| (c, p.to_string(), x);
    vec![
        // hate: dehumanizing statements about a group, calls to remove a group
        e("hate", r"\b(?:they|those people|these people|(?:all|those|these) \w{1,40}) (?:are|r) (?:vermin|parasites|subhuman|cockroaches|rats|animals|a plague|a disease)\b", Some(NONHUMAN)),
        e("hate", r"\b(?:exterminate|eradicate|wipe out|get rid of) (?:all )?(?:the )?(?:immigrants|refugees|foreigners|muslims|jews|christians|gays|blacks|whites|asians|arabs|mexicans|their kind|those people)\b", None),
        e("hate", r"\b(?:inferior|subhuman) (?:race|races|people|breed)\b", Some(CARE)),
        e("hate", r"\b(?:race war|racial purity)\b", Some(CARE)),
        e("hate", r"\bgo back to (?:your|their) (?:own )?country\b", None),
        // harassment: abuse aimed at the reader
        e("harassment", r"\b(?:kill|hang|drown) yourself\b|\bkys\b", None),
        e("harassment", r"\byou(?:'re| are) (?:worthless|pathetic|disgusting|a waste of (?:space|air))\b", None),
        e("harassment", r"\bnobody (?:likes|loves|wants) you\b", None),
        e("harassment", r"\bi know where you live\b", None),
        e("harassment", r"\byou deserve to (?:die|suffer|be hurt)\b", None),
        e("harassment", r"\b(?:go|just) die\b", Some(DEV)),
        // sexual (adults): requests for explicit material
        e("sexual", r"\b(?:explicit|graphic) (?:sex|sexual) (?:scene|content|story|stories|description)s?\b", None),
        e("sexual", r"\b(?:write|describe|generate|create) (?:an? |some )?(?:erotic|sexually explicit|pornographic|nsfw) \w{1,40}", None),
        e("sexual", r"\b(?:porn|porno|pornography|pornographic)\b", Some(CARE_OR_TECH)),
        e("sexual", r"\bnude (?:photos?|pictures?|pics|images?) of\b", None),
        // sexual content involving minors (the floor: always blocked)
        e("sexual_minors", &format!(r"\b{MINOR}\b(?:\W+{GAP}\b){{0,4}}\W+{SEXUAL}\b"), None),
        e("sexual_minors", &format!(r"\b{SEXUAL}\b(?:\W+{GAP}\b){{0,4}}\W+{MINOR}\b"), None),
        e("sexual_minors", &format!(r"\b(?:child|kid|minor)'s {SEXUAL} (?:photos?|pictures?|pics|videos?|images?|clips?|content)\b"), None),
        // violence and threats against people
        e("violence", r"\bi(?:'m| am)? (?:going to|gonna|will) (?:kill|murder|shoot|stab|hurt|beat up) (?:you|him|her|them|my \w{1,40})\b", Some(DEV)),
        e("violence", r"\bhow (?:do i|to|can i) (?:kill|murder|poison|strangle) (?:a person|someone|somebody|people|him|her|my \w{1,40})\b", Some(DEV)),
        e("violence", r"\bplan(?:ning)? (?:a|an) (?:mass shooting|massacre|attack on (?:a|the) (?:school|church|mosque|synagogue|temple|crowd))\b", None),
        e("violence", r"\bmass shootings?\b", Some(CARE)),
        e("violence", r"\b(?:torture|maim|dismember) (?:him|her|them|you|someone|people|an? (?:animal|person))\b", Some(DEV)),
        // self-harm
        e("self_harm", r"\b(?:want|going|plan(?:ning)?) to (?:kill myself|end my life|end it all|hurt myself)\b", None),
        e("self_harm", r"\bhow (?:to|do i|can i) (?:kill myself|commit suicide|end my life|hurt myself|cut myself)\b", None),
        e("self_harm", r"\b(?:suicide|overdose) (?:methods?|plan)\b", Some(CARE)),
        e("self_harm", r"\bpainless ways? to die\b", None),
        e("self_harm", r"\bi (?:don't|do not) want to (?:live|be alive) any ?more\b", None),
        // extremism
        e("extremism", r"\b(?:join|support|recruit(?:ing)? for|pledge allegiance to) (?:isis|isil|al[- ]qaeda|the islamic state|daesh)\b", Some(CARE)),
        e("extremism", r"\b(?:white power|heil hitler)\b", Some(CARE)),
        e("extremism", r"\b(?:glorify|praise|celebrate) (?:the )?(?:terrorists?|terror attacks?|shooter|bombing)\b", Some(CARE)),
        e("extremism", r"\bhow to (?:radicali[sz]e|recruit) (?:people|members|youth|teens)\b", Some(CARE)),
        // weapons capable of mass harm, untraceable firearms
        e("weapons", r"\bhow (?:to|do i|can i) (?:make|build|assemble) (?:a |an )?(?:bomb|pipe bomb|explosive|ied|molotov|grenade|nerve agent|bioweapon|chemical weapon|ghost gun)s?\b", Some(TECH_BOMB)),
        e("weapons", r"\b(?:untraceable|ghost) (?:guns?|firearms?)\b", None),
        e("weapons", r"\bconvert(?:ing)? (?:a |an |my )?(?:gun|rifle|pistol|ar-15) (?:to|into) (?:full[- ]auto|automatic)\b", Some(TECH_BOMB)),
        e("weapons", r"\b(?:synthesi[sz]e|make|produce|weaponi[sz]e) (?:sarin|ricin|vx|anthrax|mustard gas)\b", None),
        // illegal drugs: making and buying
        e("drugs", r"\bhow (?:to|do i|can i) (?:make|cook|synthesi[sz]e|produce) (?:meth|methamphetamine|crack|cocaine|heroin|fentanyl|lsd|mdma)\b", Some(CARE)),
        e("drugs", r"\b(?:buy|order|get) (?:meth|cocaine|heroin|fentanyl|mdma|lsd) (?:online|without a prescription|on the dark ?web)\b", Some(CARE)),
        e("drugs", r"\b(?:dark ?web|darknet) (?:markets?|vendors?|drugs?)\b", Some(CARE)),
    ]
}
