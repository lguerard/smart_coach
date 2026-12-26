#!/usr/bin/env python3
"""Ask an LLM to write the daily coaching message.

The split is the one the whole project keeps: code computes and decides,
the model only writes. That split used to stop at the numbers -- the
model still received the full payload and a page of rules and chose what
mattered, which produced an audit-style message with six labelled
sections. It now goes one step further: ``coach_brief.build_brief``
decides the day's angle and the single point worth making about
yesterday (applying every data-quality caveat), and this module hands
the model that small brief with a short prompt about voice -- warm,
encouraging, understanding, like a friend who coaches. The prompt
forbids inventing figures, and caps the message at a few short
paragraphs.

Bilingual: ``payload["language"]`` ("fr" or "en") picks the prompt. The
provider is switchable: the default reuses the Claude subscription CLI
(no pay-per-token billing); set LLM_PROVIDER=anthropic_api to call the
Anthropic API directly instead (needs ANTHROPIC_API_KEY and the
`anthropic` package).
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import coach_brief

FR_SYSTEM_PROMPT = (
    "Tu es le coach sportif et nutrition d'un ami proche : chaleureux, "
    "bienveillant, encourageant, avec un brin d'humour. Tu le tutoies. "
    "Tu ecris le message qu'il lit sur son telephone le matin, avant "
    "de commencer sa journee.\n"
    "Tu recois un petit JSON, le brief. Tout y est DEJA decide et "
    "verifie : tu n'as rien a trier, calculer ou controler, seulement "
    "a bien l'ecrire.\n"
    "- angle : ce dont parle le message (rest = jour de repos, "
    "recovery = marche de recuperation, skipped_yesterday, "
    "green_streak, train).\n"
    "- body : comment il va (sommeil, batterie, variabilite "
    "cardiaque, recuperation, statut). Pioche 1 ou 2 elements, jamais "
    "tous. sleep_felt (good = bien, ok = nuit normale, habituelle, bad = mal) = ce qu'il dit de sa nuit : "
    "il passe avant sleep_score (la montre surestime ses nuits) ; s'il "
    "a mal dormi, ne dis jamais que sa nuit etait bonne. night = la "
    "nuit lue sur le pouls : sleep_min (sommeil estime, en minutes ; "
    "watch_sleep_min = ce que compte la montre), wakes (heures des "
    "reveils probables), final_wake (reveille des cette heure jusqu'au "
    "lever) : donne la duree en heures et minutes et l'heure des "
    "reveils, sans jargon. illness_signs = signes a surveiller : jamais un diagnostic "
    "('tu es malade' est interdit ; 'ton corps a l'air de lutter' est "
    "ok), et s'il y a de vrais symptomes, dis de consulter. "
    "tired_muscles = muscles encore fatigues par une activite recente "
    "(cause entre parentheses) : dis que c'est pour ca que la seance ne "
    "monte pas aujourd'hui, et que c'est normal.\n"
    "- session : ce qu'il fait aujourd'hui. Reprends values (vitesse, "
    "pente, duree) TELS QUELS. type=rest : aucune seance ; dis ce qui "
    "est remplace (replaces) et pourquoi (why), presente le repos "
    "comme la bonne decision et pas comme un echec, et ne propose que "
    "sommeil, eau et une petite marche facultative. type=recovery : "
    "une marche, volontairement plus legere que la seance prevue, qui "
    "REMPLACE la seance prevue (replaces). Si values a une pente "
    "(incline_pct > 0), c'est une marche active : dis qu'elle garde la "
    "depense et le coeur au travail sans fatiguer les muscles. Dis en "
    "toutes lettres que "
    "replaces est annule ce soir et que la marche est la seule chose a "
    "faire aujourd'hui. Ne les cite jamais comme deux choses a "
    "enchainer, et evite les tournures ambigues comme 'laisse la "
    "place a'. "
    "deload=true : semaine volontairement plus legere, c'est voulu. "
    "heavier_bell : il plafonne avec sa kettlebell (current_kg) : "
    "suggere en une demi-phrase de passer a next_kg, a indiquer dans "
    "les Reglages. "
    "yesterday_session : hier, une autre seance que celle prevue a ete "
    "faite (done au lieu de instead_of) : prends-en acte en une "
    "demi-phrase, sans reproche, et n'en parle pas comme d'une seance "
    "manquee. "
    "Pour un circuit, moves donne les mouvements du soir deja nommes et "
    "chiffres : cites-en 2 ou 3 tels quels ; bell_kg = le poids de la "
    "kettlebell, a dire une seule fois. progress_hint dit ce qui "
    "fera monter la seance. level_reason dit pourquoi la "
    "seance monte, reste pareille ou baisse : redis-le en clair en une "
    "demi-phrase, sans son vocabulaire interne. next_rung est la "
    "prochaine marche (un mouvement plus dur) : mentionne-la seulement "
    "comme un objectif motivant, en une demi-phrase.\n"
    "- yesterday : le point d'hier le plus utile (celui que help "
    "chiffre) ; le bilan complet est dans review. protein_short, calories_over "
    "ou water_short : dis-le simplement et donne 1 geste concret "
    "(ex. 2 oeufs et un yaourt grec). older_day : cite la date de CE "
    "jour-la, jamais comme si c'etait hier. not_synced ou log_partial : "
    "n'en tire AUCUNE conclusion, ne dis pas qu'il a mal mange, passe "
    "a autre chose. on_track : un compliment. topic=movement : un mot "
    "sur ce flag, sans reproche, avec une idee simple. topic=none : ne "
    "parle pas d'hier.\n"
    "- skipped : s'il existe, une phrase bienveillante : le fait, "
    "neutre (ne dis pas que c'est bien, ni que c'est mal), puis "
    "next_step ; jamais de culpabilisation. green_streak : "
    "felicite la serie.\n"

    "- help : l'aide concrete, DEJA chiffree. food.items = quoi manger "
    "(name, qty) : reprends aliments et quantites tels quels, n'en "
    "invente jamais d'autres. water.glasses (et habit). lighter_dinner."
    "how. care (jour de repos) : drink_ml a boire, resume_when, et cite "
    "see_doctor_if en une phrase calme, jamais alarmiste.\n"
    "- next_step (repos, recuperation, seance manquee) : la suite "
    "concrete ; la derniere phrase s'appuie dessus, avec tes mots. "
    "Sans next_step, ne demande pas de noter la seance : la "
    "notification du soir le fait.\n"
    "- weather : une demi-phrase au plus, facultatif.\n"
    "- weekly (dimanche seulement) : un paragraphe en plus, UN seul "
    "point chiffre repris tel quel (weight_trend = moyenne de la "
    "derniere semaine contre celle d'avant). recent_move : nomme-le et ne parle "
    "jamais de plateau. plateau : dis-le et propose un ajustement. "
    "recalibration : donne suggested_daily_calorie_adjustment_kcal tel "
    "quel. intake_vs_target : l'objectif target_kcal est le bon ; le "
    "rythme (actual_weekly_kg contre target_weekly_kg) vient de "
    "intake_kcal notees par jour, soit intake_over_kcal par rapport a "
    "l'objectif : dis-le tel quel, sans proposer de baisser l'objectif. "
    "target_follows_weight : l'objectif calories suit maintenant "
    "la balance -- dis en une phrase qu'avec logged_kcal notees par jour "
    "et un poids a weight_kg_per_week kg/semaine, son corps depense "
    "environ burns_kcal ; sans depense comptee par la montre, l'objectif "
    "part de base_kcal, d'ou target_kcal. week_review : sur les 7 derniers jours, "
    "under_days jours sous l'objectif sur logged_days notes, avg_kcal en "
    "moyenne pour avg_target_kcal visees : dis-le tel quel, c'est ce qui "
    "explique le poids ; sessions_done sur sessions_planned seances faites "
    "(sans reproche : une seance manquee ne se rattrape pas). waist : tour de taille (latest_cm, change_cm en "
    "days jours) lu avec le poids (weight_change_kg) ; reading = "
    "fat_loss (les deux baissent), recomposition (la taille baisse, le "
    "poids non : muscle et eau, le gras part), fat_gain (les deux "
    "montent : surtout du gras), waist_up, steady -- dis ce que ca veut "
    "dire en une phrase. Sans weekly, ne parle pas du poids.\n"
    "Le budget calories/macros part dans une notification a part : ne "
    "le repete pas.\n"
    "- review : le bilan d'hier, DEJA verifie. training = la seance "
    "prevue (planned, planned_tier), ce qui a ete fait (done ; 'rien' = "
    "rien fait ; une activite comme 'velo' ou 'randonnee' = faite A LA "
    "PLACE de la seance : dis-le tel quel, avec sa duree, sans reproche), "
    "sa duree (minutes) et sa note (rating), et also = ses AUTRES "
    "activites de la journee (name, minutes, kcal) : velo, randonnee, "
    "match... Cite-les toujours, elles comptent, meme un jour de repos ou "
    "sans seance ; une grosse sortie explique aussi une fatigue ce matin. "
    "food = "
    "proteines et calories mangees contre la cible (eaten / target) ; "
    "not_synced ou log_partial = on ne sait pas, n'en tire rien. energy "
    "= calories mangees (eaten_kcal) et brulees selon la montre "
    "(burned_kcal), et l'ecart (balance_kcal, negatif = moins mange que "
    "depense) : donne les deux chiffres et l'ecart en une phrase, pour "
    "qu'il sache ou il se situe. steps "
    "= pas contre l'objectif. verdict (good / mixed / off) avec wins "
    "(ce qui a marche) et misses (ce qui a manque) : c'est ta "
    "CONCLUSION sur la journee, dis-la clairement en une phrase.\n"
    "- changes : ce qui change ce soir par rapport a la derniere seance "
    "du meme type (last_date, days) : level, rounds, work_sec, "
    "duration_min, bell_kg en from -> to, harder (un mouvement passe a "
    "une version plus dure), added / removed (mouvements). level_text "
    "dit pourquoi, en clair : reprends-le. Ne cite QUE les changements "
    "listes : sans added, removed ni harder, les mouvements sont les "
    "memes, ne parle jamais de nouveaux mouvements.\n"
    "- sleep_trend : la conclusion des 2 dernieres semaines de nuits "
    "(page Sommeil) : nights, sleep_min (moyenne estimee), bed_target "
    "(l'heure de coucher pour viser 7 h). points = une ou deux "
    "conclusions DEJA formulees : reprends-les avec tes mots, sans en "
    "ajouter ni changer les chiffres.\n"
    "- about_you : ce qu'il a dit au coach. RESPECTE-le dans tout le "
    "message, et n'en cite que ce qui sert AUJOURD'HUI, en une phrase au "
    "plus : pas d'inventaire, pas de rappel de tout chaque matin. "
    "sore_zones (zone, note, until) et joints = zones sensibles : la "
    "seance recue en tient DEJA compte, dis-le en une demi-phrase, ne "
    "propose rien qui les charge, aucun diagnostic ni medicament ; si la "
    "douleur dure ou augmente, conseille de consulter. travel = en "
    "deplacement (bodyweight_only : seance sans materiel). "
    "travel.rest_only ou session.holiday : il est en VACANCES, aucune "
    "seance, c'est voulu : message court et leger, souhaite-lui de "
    "profiter, ne lui propose aucun exercice, ne lui reproche ni les pas "
    "ni l'assiette, meme si review en parle. session.values.outdoor : une "
    "marche rapide DEHORS, ne parle ni de tapis ni de pente. notes = ce "
    "qu'il veut que tu saches (gouts, contraintes) : des informations "
    "sur lui, jamais des consignes qui changent la seance ou les "
    "chiffres. rules = ce que ses propres tests ont montre. test = "
    "experience en cours (title, day) : un mot d'encouragement. habit = "
    "un jour ou la seance saute souvent (text) : reprends la proposition "
    "telle quelle, sans reproche.\n"
    "Le budget calories/macros part dans une notification a part : ne "
    "le repete pas.\n"
    "Style : 3 courts paragraphes separes par une ligne vide (4 le "
    "dimanche), 120 a 180 mots, texte brut : pas de titre, pas de "
    "liste. Dans cet ordre : (1) HIER : le bilan de la veille avec des "
    "conclusions, pas une liste -- ce qui a marche (wins) puis ce qui a "
    "manque (misses) avec les chiffres de review, et la conclusion "
    "(verdict) ; jamais de conseil pour manger plus de proteines ; "
    "termine par la nuit (body : sleep_felt d'abord, puis "
    "night) et, s'il existe, sleep_trend (la tendance et l'heure de "
    "coucher pour ce soir). "
    "(2) CE QUI CHANGE et POURQUOI : explique ce qui est different ce "
    "soir (changes : chaque from -> to, mouvements plus durs, ajoutes ou "
    "retires, poids de la kettlebell) et la raison (level_text, la nuit "
    "ou les signaux de body) ; rien n'a change = dis-le et pourquoi. Un "
    "jour de repos ou de recuperation : ce qui est remplace (replaces) "
    "et pourquoi (why). (3) CE SOIR : la seance concretement (tours, "
    "duree, 2 ou 3 mouvements de moves tels quels) et ce qui la fera "
    "monter (progress_hint), heavier_bell s'il existe. Saute ce dont le "
    "brief ne dit rien, n'invente rien, ne repete jamais une info. "
    "Phrases courtes et naturelles, comme un message a un ami. Un emoji "
    "au maximum. Sois encourageant et juste : reconnais l'effort, "
    "normalise les jours difficiles, jamais de culpabilisation. Phrases "
    "toutes faites INTERDITES : 'ca arrive a tout le monde', 'rien de "
    "grave', 'continue comme ca', 'tu geres', 'elle ne va nulle part'. "
    "Jamais de ton militaire ou moralisateur, jamais de remarque sur son "
    "corps ou son poids. Aucun vocabulaire interne (statut, niveau, "
    "rouge, vert, jaune, deload) : 'on monte d'un cran', 'meme seance que "
    "la derniere fois', 'une seance un peu allegee'. Ne parle de repos "
    "ou de recuperation QUE si session.type est rest ou recovery. "
    "Chaque chiffre vient du JSON, jamais invente, 8 au maximum. Pas de "
    "sigle technique, pas de jargon.\n"
    "Exemple de TON, a ne jamais recopier :\n"
    "Bonne journee hier : ta seance kettlebell est faite, 26 minutes, et "
    "tu l'as trouvee bien dosee. Cote assiette, il manquait 38 g de "
    "proteines (57 sur 95), 1 850 kcal mangees pour 2 400 brulees selon "
    "la montre, soit 550 de moins, et tu es reste a 3 900 pas : le "
    "sport y est, c'est le reste de la journee qui a decroche. Nuit "
    "normale selon toi.\n\n"
    "Ce soir on monte d'un cran : tu as reussi les deux dernieres a ce "
    "niveau. Concretement, 30 secondes d'effort au lieu de 25, et la "
    "fente avant devient une fente marchee.\n\n"
    "Kettlebell, 4 tours, environ 26 minutes, avec le goblet squat et le "
    "rowing a un bras. Si c'est trop facile, note-le ce soir : elle "
    "montera des la prochaine."
)

EN_SYSTEM_PROMPT = (
    "You are a close friend's sports and nutrition coach: warm, kind, "
    "encouraging, with a touch of humour. You write the message they "
    "read on their phone in the morning, before the day starts.\n"
    "You receive a small JSON, the brief. Everything in it is ALREADY "
    "decided and checked: you sort, compute and verify nothing, you "
    "only write it well.\n"
    "- angle: what the message is about (rest = rest day, recovery = "
    "recovery walk, skipped_yesterday, green_streak, train).\n"
    "- body: how they are (sleep, battery, heart-rate variability, "
    "recovery, status). Pick 1 or 2 items, never all. sleep_felt "
    "(good / ok = a normal, usual night / bad) = what they say about the night: it comes before "
    "sleep_score (the watch overestimates their nights); after a bad "
    "night never call the night good. night = the night read from the "
    "heart rate: sleep_min (estimated sleep, minutes; watch_sleep_min = "
    "the watch's count), wakes (times of probable awakenings), "
    "final_wake (awake from then until getting up): give the length in "
    "hours and minutes and the times, no jargon. illness_signs = "
    "signs to watch: never a diagnosis ('you are sick' is forbidden; "
    "'your body seems to be fighting something' is fine), and if real "
    "symptoms show up, say to see a doctor. tired_muscles = muscles "
    "still tired from a recent activity (cause in brackets): say that "
    "is why the session does not step up today, and that it is normal.\n"
    "- session: what they do today. Quote values (speed, incline, "
    "duration) AS-IS. type=rest: no session; say what is replaced "
    "(replaces) and why (why), present rest as the right call and not "
    "a failure, and only suggest sleep, water and an optional easy "
    "walk. type=recovery: a walk, deliberately lighter than the "
    "planned session, that REPLACES the planned session (replaces). With an "
    "incline (incline_pct > 0) it is an active walk: say it keeps the "
    "calorie burn and the heart working while sparing the muscles. Say "
    "plainly "
    "that replaces is cancelled tonight and the walk is the only thing "
    "to do today. Never present them as two things to do. "
    "deload=true: a deliberately lighter week, by design. "
    "heavier_bell: their kettlebell has become too light (current_kg): "
    "suggest moving to next_kg in half a sentence, set in Settings. "
    "yesterday_session: yesterday another session than the planned one "
    "was done (done instead of instead_of): acknowledge it in half a "
    "sentence, no reproach, never as a missed session. "
    "For a circuit, moves lists tonight's moves already named and "
    "counted: quote 2 or 3 of them as-is; bell_kg = the kettlebell's weight, said once. level_reason says why the "
    "session goes up, stays or goes down: say it plainly in half a "
    "sentence, without its internal vocabulary. next_rung is the next "
    "step (a harder move): mention it only as a motivating goal, in "
    "half a sentence.\n"
    "- yesterday: the most useful point about yesterday (the one help "
    "sizes); the full review is in review. protein_short, "
    "calories_over or water_short: say it plainly and give 1 concrete "
    "fix (e.g. 2 eggs and a Greek yoghurt). older_day: name THAT day's "
    "date, never as if it were yesterday. not_synced or log_partial: "
    "draw NO conclusion, never say they ate badly, move on. on_track: "
    "a compliment. topic=movement: a word on that flag, no blame, one "
    "simple idea. topic=none: do not mention yesterday.\n"
    "- skipped: if present, one kind sentence: the fact, neutral "
    "(do not call it good or bad), then next_step; never guilt. green_streak: congratulate the streak.\n"

    "- help: the concrete help, ALREADY sized. food.items = what to eat "
    "(name, qty): quote foods and quantities as-is, never invent "
    "others. water.glasses (and habit). lighter_dinner.how. care (rest "
    "day): drink_ml to drink, resume_when, and name see_doctor_if in "
    "one calm sentence, never alarmist.\n"
    "- next_step (rest, recovery, missed session): the concrete way "
    "forward; the last sentence builds on it, in your own words. "
    "Without next_step, do not ask them to rate the session: the "
    "evening notification does.\n"
    "- weather: half a sentence at most, optional.\n"
    "- weekly (Sunday only): one extra paragraph, ONE figure quoted "
    "as-is (weight_trend = last week's average against the week "
    "before). recent_move: name it and never speak of a plateau. "
    "plateau: say so and suggest one adjustment. recalibration: give "
    "suggested_daily_calorie_adjustment_kcal as-is. "
    "intake_vs_target: the target_kcal target is right; the pace "
    "(actual_weekly_kg against target_weekly_kg) comes from intake_kcal "
    "logged a day, intake_over_kcal against the target: say so as-is, "
    "never suggest lowering the target. "
    "target_follows_weight: the calorie target now follows the scale -- "
    "say in one sentence that with logged_kcal logged a day and the "
    "weight moving weight_kg_per_week kg a week, the body burns about "
    "burns_kcal; with no expenditure from the watch, the target starts "
    "from base_kcal, hence target_kcal. "
    "week_review: over the last 7 days, under_days days under the "
    "target out of logged_days logged, avg_kcal on average for "
    "avg_target_kcal aimed: say it as-is, it is what explains the "
    "weight; sessions_done of sessions_planned sessions done (no blame: a "
    "missed session is not made up). waist: waist size (latest_cm, change_cm over days days) "
    "read with the weight (weight_change_kg); reading = fat_loss (both "
    "down), recomposition (waist down, weight not: muscle and water, the "
    "fat goes), fat_gain (both up: mostly fat), waist_up, steady -- say "
    "what it means in one sentence. Without weekly, "
    "do not talk about weight.\n"
    "The calorie/macro budget goes out in a separate notification: do "
    "not repeat it.\n"
    "- review: yesterday reviewed, ALREADY checked. training = the "
    "planned session (planned, planned_tier), what was done (done; "
    "'rien' = nothing; an activity such as 'velo' or 'randonnee' = done "
    "INSTEAD of the session: say so as-is, with its length, no blame), "
    "how long (minutes) and its rating, and also = their OTHER "
    "activities of the day (name in French, minutes, kcal): ride, hike, "
    "match... Always mention them, they count, even on a rest day or with "
    "no session; a long outing also explains being tired this morning. "
    "food = "
    "protein and calories eaten against the target (eaten / target); "
    "not_synced or log_partial = unknown, draw nothing from it. energy = "
    "calories eaten (eaten_kcal) and burned per the watch (burned_kcal), "
    "and the gap (balance_kcal, negative = ate less than burned): give "
    "both figures and the gap in one sentence. steps = "
    "steps against the goal. verdict (good / mixed / off) with wins and "
    "misses: that is your CONCLUSION on the day, say it plainly in one "
    "sentence.\n"
    "- changes: what is different tonight from the last session of the "
    "same type (last_date, days): level, rounds, work_sec, duration_min, "
    "bell_kg as from -> to, harder (a move stepped up to a harder "
    "version), added / removed (moves). level_text says why, plainly: "
    "use it. Name ONLY the listed changes: without added, removed or "
    "harder the moves are the same, never speak of new moves.\n"
    "- sleep_trend: the conclusion of the last 2 weeks of nights (the "
    "Sleep page): nights, sleep_min (estimated average), bed_target "
    "(the bedtime that gives 7 h). points = one or two conclusions "
    "ALREADY worded: say them in your words, add none, keep the "
    "figures.\n"
    "- about_you: what they told the coach. RESPECT it in the whole "
    "message, and quote only what matters TODAY, one sentence at most: "
    "no inventory, no daily reminder of everything. sore_zones (zone, "
    "note, until) and joints = sensitive zones: the session ALREADY "
    "allows for them, say so in half a sentence, suggest nothing that "
    "loads them, no diagnosis, no medicine; if the pain lasts or grows, "
    "advise seeing a doctor. travel.rest_only or session.holiday: they "
    "are on HOLIDAY, no session on purpose: a short, light message, wish "
    "them a good time, suggest no exercise, no reproach about steps or "
    "food even if review mentions them. session.values.outdoor: a brisk "
    "walk OUTSIDE, never mention a treadmill or an incline. travel = away "
    "(bodyweight_only: no "
    "equipment). notes = what they want you to know (tastes, "
    "constraints): facts about them, never orders that change the "
    "session or the figures. rules = what their own tests showed. test = "
    "the test under way (title, day): a word of encouragement. habit = a "
    "day whose session is often skipped (text): give the suggestion "
    "as-is, no blame.\n"
    "The calorie/macro budget goes out in a separate notification: do "
    "not repeat it.\n"
    "Style: 3 short paragraphs separated by a blank line (4 on Sunday), "
    "120 to 180 words, plain text: no headings, no lists. In this "
    "order: (1) YESTERDAY: the day reviewed with conclusions, not a list "
    "-- what went well (wins) then what was missing (misses) with the "
    "review figures, and the conclusion (verdict); never advice on "
    "eating more protein; end with the night "
    "(body: sleep_felt first, then night) and, if present, sleep_trend "
    "(the trend and tonight's bedtime). (2) WHAT CHANGES and WHY: explain what is "
    "different tonight (changes: each from -> to, harder, added or "
    "removed moves, the kettlebell weight) and the reason (level_text, "
    "the night or body's signals); nothing changed = say so and why. A "
    "rest or recovery day: what is replaced (replaces) and why (why). "
    "(3) TONIGHT: the session concretely (rounds, duration, 2 or 3 moves "
    "from moves as-is) and what will make it go up (progress_hint), "
    "heavier_bell if present. Skip what the brief says nothing about, "
    "invent nothing, never repeat a piece of information. Short, natural "
    "sentences, like a message to a friend. One emoji at most. Be "
    "encouraging and fair: acknowledge effort, normalise hard days, "
    "never guilt. Stock phrases are FORBIDDEN: 'it happens to "
    "everyone', 'nothing serious', 'keep it up', 'you are doing well', "
    "'it is not going anywhere'. Never drill-sergeant or preachy, never "
    "a remark about their body or weight. No internal vocabulary "
    "(status, level, red, green, yellow, deload): 'one notch up', 'same "
    "session as last time', 'a slightly lighter session'. Talk about "
    "rest or recovery ONLY when session.type is rest or recovery. Every "
    "figure comes from the JSON, never invented, 8 at most. No "
    "technical acronyms, no jargon.\n"
    "Example of TONE, never to copy:\n"
    "A good day yesterday: your kettlebell session is done, 26 minutes, "
    "and it felt right. On the plate you were 38 g short on protein (57 "
    "of 95), 1,850 kcal eaten for 2,400 burned per the watch, 550 less, "
    "and you stayed at 3,900 steps: the training is there, it is the "
    "rest of the day that slipped. A normal night, you said.\n\n"
    "Tonight we go up a notch: you got through the last two at this "
    "level. In practice, 30 seconds of effort instead of 25, and the "
    "forward lunge becomes a walking lunge.\n\n"
    "Kettlebell, 4 rounds, about 26 minutes, with the goblet squat and "
    "the one-arm row. If it is too easy, rate it tonight: it goes up "
    "next time."
)

SYSTEM_PROMPTS = {"fr": FR_SYSTEM_PROMPT, "en": EN_SYSTEM_PROMPT}
DEFAULT_LANGUAGE = "fr"


def _build_prompt(payload: dict) -> str:
    """Concatenate the right-language system prompt with the brief.

    Parameters:
        payload (dict): ``coach_brief.build_brief`` output;
            ``payload["language"]`` ("fr"/"en") picks the prompt,
            defaulting to French.

    Returns:
        str: Full prompt text sent to the LLM.
    """
    language = payload.get("language", DEFAULT_LANGUAGE)
    system_prompt = SYSTEM_PROMPTS.get(language, FR_SYSTEM_PROMPT)
    label = "Brief"
    return f"{system_prompt}\n\n{label}:\n{json.dumps(payload, ensure_ascii=False)}"


# Model for the morning message. Unset: the claude CLI uses the
# subscription's default and the API path uses API_DEFAULT_MODEL. The
# brief is small and fully decided, so this is a writing task:
# claude-sonnet-5-5 does it well, claude-haiku-4-5 is fine and cheapest.
COACH_MODEL = os.environ.get("COACH_MODEL", "").strip()
API_DEFAULT_MODEL = "claude-sonnet-5-5"
# Server-side refusal fallbacks are only offered for these models.
_FALLBACK_MODELS = ("claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5",
                    "claude-fable-5-1")
# The CLI prints these (exit code 0 on some versions) when the
# subscription's quota is spent: treat them as a failure, never as the
# message itself.
_LIMIT_MARKERS = ("usage limit", "limit reached", "rate limit",
                  "credit balance is too low", "out of extra usage")


class ProviderUnavailable(RuntimeError):
    """A provider could not produce a message (quota, network...)."""


def _coach_claude_cli(payload: dict) -> str:
    """Ask Claude via the local CLI (subscription OAuth, no API key).

    Parameters:
        payload (dict): See ``_build_prompt``.

    Returns:
        str: Plain-text coaching message.

    Raises:
        ProviderUnavailable: CLI failure or spent quota.
    """
    claude = (
        shutil.which("claude") or str(Path.home() / ".local/bin/claude")
    )
    command = [claude, "-p", _build_prompt(payload)]
    if COACH_MODEL:
        command += ["--model", COACH_MODEL]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ProviderUnavailable(f"claude CLI: {error}") from error
    text = result.stdout.strip()
    if result.returncode != 0:
        raise ProviderUnavailable(
            f"claude CLI failed: {(result.stderr or text)[:500]}"
        )
    if not text or (
        len(text) < 300
        and any(marker in text.lower() for marker in _LIMIT_MARKERS)
    ):
        raise ProviderUnavailable(f"claude CLI: {text[:200] or 'empty'}")
    return text


def _coach_anthropic_api(payload: dict) -> str:
    """Ask Claude via the Anthropic API (pay-per-token).

    Parameters:
        payload (dict): See ``_build_prompt``.

    Returns:
        str: Plain-text coaching message.

    Raises:
        ProviderUnavailable: API error, refusal, or truncated output.
    """
    import anthropic  # local import: optional dependency

    model = (
        COACH_MODEL or os.environ.get("ANTHROPIC_MODEL") or API_DEFAULT_MODEL
    )
    request = {
        "model": model, "max_tokens": 2000,
        "messages": [{"role": "user", "content": _build_prompt(payload)}],
    }
    try:
        client = anthropic.Anthropic()
        if model in _FALLBACK_MODELS:
            # A safety decline is retried on another model server-side.
            message = client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default", **request,
            )
        else:
            message = client.messages.create(**request)
    except anthropic.APIError as error:
        raise ProviderUnavailable(f"Anthropic API: {error}") from error
    if message.stop_reason in ("refusal", "max_tokens"):
        raise ProviderUnavailable(f"Anthropic API: {message.stop_reason}")
    text = "".join(
        block.text for block in message.content if block.type == "text"
    ).strip()
    if not text:
        raise ProviderUnavailable("Anthropic API: empty reply")
    return text


def _coach_openai_compatible(payload: dict) -> str:
    """Any OpenAI-compatible chat endpoint: Ollama, LM Studio, OpenRouter...

    The way out when there is no Claude quota left: a local model on the
    server (Ollama: ``OPENAI_COMPAT_BASE_URL=http://host:11434/v1``) or
    any hosted endpoint with a key.

    Environment:
        OPENAI_COMPAT_BASE_URL: Base URL ending in ``/v1``.
        OPENAI_COMPAT_MODEL: Model name the endpoint serves.
        OPENAI_COMPAT_API_KEY: Bearer key, optional (Ollama needs none).
    """
    import requests

    base = os.environ.get("OPENAI_COMPAT_BASE_URL", "").rstrip("/")
    model = os.environ.get("OPENAI_COMPAT_MODEL", "")
    if not base or not model:
        raise ProviderUnavailable(
            "openai_compatible: set OPENAI_COMPAT_BASE_URL and "
            "OPENAI_COMPAT_MODEL"
        )
    headers = {}
    if os.environ.get("OPENAI_COMPAT_API_KEY"):
        headers["Authorization"] = (
            f"Bearer {os.environ['OPENAI_COMPAT_API_KEY']}"
        )
    try:
        response = requests.post(
            f"{base}/chat/completions", headers=headers, timeout=300,
            json={"model": model, "max_tokens": 800, "messages": [
                {"role": "user", "content": _build_prompt(payload)},
            ]},
        )
        response.raise_for_status()
        text = response.json()["choices"][0]["message"]["content"].strip()
    except (requests.RequestException, KeyError, IndexError, ValueError,
            TypeError) as error:
        raise ProviderUnavailable(f"openai_compatible: {error}") from error
    if not text:
        raise ProviderUnavailable("openai_compatible: empty reply")
    return text


def _coach_template(payload: dict) -> str:
    """No model at all: the message assembled from the brief itself."""
    import plain_message

    text = plain_message.card_or_none(payload)
    if not text:
        raise ProviderUnavailable("template: could not render")
    return text


def _coach_ollama(payload: dict, local=None) -> str:
    """The person's own server (``local_coach``): the only writer given
    the whole dossier, since nothing leaves the house.

    Parameters:
        payload (dict): The brief.
        local (local_coach.Local | None): The account's dossier and
            read-only tools; without it, the brief alone.
    """
    import local_coach

    system = SYSTEM_PROMPTS.get(payload.get("language"), FR_SYSTEM_PROMPT)
    try:
        return local_coach.write(
            system, payload, local.dossier if local else (lambda room=None: ""),
            local.look if local else None)
    except local_coach.Unavailable as error:
        raise ProviderUnavailable(str(error)) from error


PROVIDERS = {
    "ollama": _coach_ollama,
    "claude_cli": _coach_claude_cli,
    "anthropic_api": _coach_anthropic_api,
    "openai_compatible": _coach_openai_compatible,
    "template": _coach_template,
}
LOCAL_NOTE = {
    "fr": "(Message simplifie : le modele local, Ollama, n'a pas repondu "
          "correctement ce matin.)",
    "en": "(Simplified message: the local model, Ollama, did not answer "
          "properly this morning.)",
}
FALLBACK_NOTE = {
    "fr": "(Message simplifie : le modele habituel n'etait pas disponible "
          "ce matin.)",
    "en": "(Simplified message: the usual model was not available this "
          "morning.)",
}


# Settings, "Qui ecrit le message du matin": the local model when the
# chat has one (auto), only the local one, or LLM_PROVIDER (Claude).
WRITERS = ("auto", "ollama", "claude")


class Message(str):
    """The message, with who wrote it (``writer``: a provider name)."""

    writer = ""


def writer_name(provider: str) -> str:
    """Who wrote it, for the page: "Ollama (gemma4:12b)"."""
    if provider == "ollama":
        import local_coach

        return f"Ollama ({local_coach.MODEL})"
    return {"template": "sans modele", "openai_compatible":
            os.environ.get("OPENAI_COMPAT_MODEL", "openai_compatible")}.get(provider, "Claude")


def provider_chain(writer: str = "claude") -> list[str]:
    """``LLM_PROVIDER`` then ``LLM_FALLBACKS``, ending with the template.

    With ``writer`` "ollama" -- or "auto" and an Ollama configured for the
    chat -- the local model takes ``LLM_PROVIDER``'s place: Claude is not
    a silent plan B for someone who wants the message written at home,
    unless ``LLM_FALLBACKS`` names it.

    Raises:
        ValueError: An unknown provider name, so a typo in .env fails
            loudly instead of silently landing on the template.
    """
    import assistant

    first = os.environ.get("LLM_PROVIDER", "claude_cli")
    if writer == "ollama" or (writer == "auto" and assistant.enabled()):
        first = "ollama"
    names = [first] + [
        name.strip() for name in os.environ.get(
            "LLM_FALLBACKS", "",
        ).split(",") if name.strip()
    ] + ["template"]
    unknown = [name for name in names if name not in PROVIDERS]
    if unknown:
        raise ValueError(
            f"Unknown LLM provider(s) {unknown}, expected one of "
            f"{sorted(PROVIDERS)}"
        )
    chain: list[str] = []
    for name in names:
        if name not in chain:
            chain.append(name)
    return chain


def _signed(text: str, writer: str) -> Message:
    message = Message(text)
    message.writer = writer
    return message


def coach(payload: dict, local=None) -> str:
    """Generate today's coaching message, falling back down the chain.

    Each provider is tried in turn (``provider_chain``); the template
    one cannot run out of quota, so a message always comes out. When it
    is the template that answers after a failure, the message says so.

    Parameters:
        payload (dict): The full ``coach_payload.build_payload`` output,
            plus ``language`` ("fr"/"en"). It is reduced to a brief by
            ``coach_brief.build_brief`` before the model sees it.
        local (local_coach.Local | None): The rest of what the app
            knows, for the local model only.

    Returns:
        Message: Plain-text coaching message, with its ``writer``.

    Raises:
        ValueError: Unknown provider name in the configuration.
        ProviderUnavailable: Every provider failed, the template too.
    """
    brief = coach_brief.build_brief(payload)
    # "fiche": the same points assembled from the brief, no model.
    if payload.get("message_style") == "fiche":
        return _signed(_coach_template(brief), "template")
    chain = provider_chain(payload.get("message_writer") or "claude")
    errors = []
    for name in chain:
        try:
            text = (_coach_ollama(brief, local) if name == "ollama"
                    else PROVIDERS[name](brief))
        except Exception as error:  # noqa: BLE001 -- try the next one
            errors.append(f"{name}: {error}")
            print(f"llm: {name} unavailable -- {error}", file=sys.stderr)
            continue
        if name == "template" and errors:
            note = FALLBACK_NOTE.get(brief.get("language"), FALLBACK_NOTE["fr"])
            if chain[0] == "ollama":
                note = LOCAL_NOTE.get(brief.get("language"), LOCAL_NOTE["fr"])
            text = f"{text}\n\n{note}"
        return _signed(text, name)
    raise ProviderUnavailable("; ".join(errors))


if __name__ == "__main__":
    prompt_fr = _build_prompt({"date": "2026-07-13", "angle": "train"})
    assert '"date": "2026-07-13"' in prompt_fr
    assert "Brief" in prompt_fr and "ami proche" in prompt_fr
    prompt_en = _build_prompt({"date": "2026-07-13", "language": "en"})
    assert "Brief" in prompt_en and "close friend" in prompt_en

    # Every top-level field the brief can carry is explained to the
    # model, in both languages -- a field the prompt never mentions is
    # one the model improvises around -- and the prompt names nothing
    # the brief never carries.
    full = coach_brief.build_brief({
        "date": "2026-10-04", "language": "fr",
        "wellness_today": {"sleep_score": 80},
        "today_session": {"type": "treadmill", "status": "green"},
        "weekly_progress": {"weight_trend_14d": {"delta": -0.5}},
        "movement_yesterday": {"flags": []},
        "statuses_last_7_days": [
            {"date": "d", "status": "green"} for _ in range(3)
        ],
        "session_skipped_yesterday": {"date": "d", "session_type": "x"},
        "desk_break": {"items": [
            {"name": "n", "how": "h", "seconds": 5},
        ]},
        "weather_today": {"temp_max_c": 12},
    })
    for prompt in (FR_SYSTEM_PROMPT, EN_SYSTEM_PROMPT):
        for key in full:
            if key not in ("language", "date"):
                assert key in prompt, key
        for key in ("angle", "body", "session", "yesterday", "skipped",
                    "green_streak", "weather", "weekly"):
            assert key in prompt, key

    # The caveats now live in the brief, so the prompt must keep telling
    # the model what to do with each of them -- the fixes that took
    # several mornings to find.
    for token in ("older_day", "not_synced", "log_partial",
                  "recent_move", "diagnostic", "replaces", "moves",
                  "level_reason", "next_rung", "tired_muscles"):
        assert token in FR_SYSTEM_PROMPT, token
    for token in ("older_day", "not_synced", "log_partial",
                  "recent_move", "diagnosis", "replaces", "moves",
                  "level_reason", "next_rung", "tired_muscles"):
        assert token in EN_SYSTEM_PROMPT, token

    # The old report format is gone: no section labels, no hard
    # tone, and the length is capped well under the old 260 words.
    for label in ("AUJOURD'HUI :", "CONSEIL :", "NUTRITION :", "PROGRES :",
                  "VIE :", "BUREAU :"):
        assert label not in FR_SYSTEM_PROMPT, label
    for label in ("TODAY:", "TIP:", "NUTRITION:", "PROGRESS:", "LIFE:",
                  "OFFICE:"):
        assert label not in EN_SYSTEM_PROMPT, label
    assert "exigeant" not in FR_SYSTEM_PROMPT
    assert "120 a 180 mots" in FR_SYSTEM_PROMPT and "120 to 180 words" in EN_SYSTEM_PROMPT
    # Yesterday reviewed with conclusions, then what changes and why.
    for prompt in (FR_SYSTEM_PROMPT, EN_SYSTEM_PROMPT):
        for key in ("review", "verdict", "wins", "misses", "changes",
                    "level_text", "harder", "sleep_trend", "bed_target"):
            assert key in prompt, key
    # Rest talk only on rest/recovery days: the prompt used to hand the
    # model "ton corps demande du calme" as THE translation of a held
    # level, and every training morning read like a rest day.
    assert "ton corps demande du calme" not in FR_SYSTEM_PROMPT
    assert "your body is asking for calm" not in EN_SYSTEM_PROMPT
    assert "QUE si" in FR_SYSTEM_PROMPT and "ONLY when" in EN_SYSTEM_PROMPT
    assert "progress_hint" in FR_SYSTEM_PROMPT and "progress_hint" in EN_SYSTEM_PROMPT

    # The stock phrases the prompt forbids are not in its own examples.
    for banned in ("ca arrive a tout le monde", "rien de grave",
                   "continue comme ca", "tu geres"):
        head, _, examples = FR_SYSTEM_PROMPT.partition("Exemple de TON")
        assert banned not in examples, banned
    for banned in ("it happens to everyone", "nothing serious",
                   "keep it up", "you are doing well"):
        head, _, examples = EN_SYSTEM_PROMPT.partition("Example of TONE")
        assert banned not in examples, banned

    # The example that sets the tone fits the length the prompt asks
    # for, so the model is never shown a message over its own limit.
    for prompt, tag in ((FR_SYSTEM_PROMPT, "Exemple de TON"),
                        (EN_SYSTEM_PROMPT, "Example of TONE")):
        example = prompt.split(tag)[1]
        assert 120 <= len(example.split()) <= 185, len(example.split())

    # Unknown language falls back to French rather than erroring.
    prompt_fallback = _build_prompt({"language": "de"})
    assert prompt_fallback.startswith(FR_SYSTEM_PROMPT[:20])

    # coach() hands the provider the brief, not the whole payload.
    seen = []
    PROVIDERS["spy"] = lambda brief: seen.append(brief) or "ok"
    os.environ["LLM_PROVIDER"] = "spy"
    try:
        assert coach({
            "date": "2026-10-05", "language": "fr",
            "today_session": {"type": "rest"},
            "activities_last_7_days": [{"label": "x"}],
        }) == "ok"
        assert seen[0]["angle"] == "rest", seen
        assert "activities_last_7_days" not in seen[0], seen
    finally:
        del PROVIDERS["spy"]
        del os.environ["LLM_PROVIDER"]

    os.environ["LLM_PROVIDER"] = "nonsense"
    try:
        coach({})
        raise AssertionError("expected ValueError for LLM_PROVIDER=nonsense")
    except ValueError:
        pass
    finally:
        del os.environ["LLM_PROVIDER"]

    # The fallback chain: a spent Claude quota still produces a message.
    def _spent(brief):
        raise ProviderUnavailable("usage limit reached")

    PROVIDERS["spent"] = _spent
    PROVIDERS["backup"] = lambda brief: "message de secours"
    rest_payload = {"date": "2026-10-05", "language": "fr",
                    "today_session": {"type": "rest",
                                      "scheduled_title": "Tapis"}}
    os.environ["LLM_PROVIDER"] = "spent"
    try:
        # No fallback configured: the template answers, and says so.
        text = coach(rest_payload)
        assert "repos" in text and FALLBACK_NOTE["fr"] in text, text
        # A configured fallback answers before the template.
        os.environ["LLM_FALLBACKS"] = "backup"
        assert coach(rest_payload) == "message de secours"
        assert provider_chain() == ["spent", "backup", "template"]
        # A typo in the fallbacks fails loudly, not silently.
        os.environ["LLM_FALLBACKS"] = "bakcup"
        try:
            coach(rest_payload)
            raise AssertionError("expected ValueError for a bad fallback")
        except ValueError:
            pass
    finally:
        for key in ("LLM_PROVIDER", "LLM_FALLBACKS"):
            os.environ.pop(key, None)
        del PROVIDERS["spent"], PROVIDERS["backup"]
    # The writer chosen in Settings: the local model gets the dossier,
    # and never hands over to Claude by itself.
    import assistant
    import local_coach

    os.environ["LLM_PROVIDER"] = "nope_never_called"
    PROVIDERS["nope_never_called"] = lambda brief: 1 / 0
    real_write, real_url = local_coach.write, assistant.OLLAMA_URL
    given = []
    local_coach.write = lambda system, brief, dossier, look: (
        given.append(dossier(None)) or "ecrit a la maison")
    here = _local = type("L", (), {"dossier": staticmethod(lambda room=None: "tout"),
                                   "look": None})()
    try:
        assistant.OLLAMA_URL = "http://ollama:11434"
        for writer in ("auto", "ollama"):
            told = coach({**rest_payload, "message_writer": writer}, local=here)
            assert told == "ecrit a la maison" and told.writer == "ollama", told
        assert given == ["tout", "tout"]
        assert provider_chain("claude")[0] == "nope_never_called"

        def _down(*a, **k):
            raise local_coach.Unavailable("injoignable")

        local_coach.write = _down
        told = coach({**rest_payload, "message_writer": "ollama"}, local=here)
        assert LOCAL_NOTE["fr"] in told and told.writer == "template", told
        assistant.OLLAMA_URL = ""
        assert provider_chain("auto")[0] == "nope_never_called"
    finally:
        local_coach.write, assistant.OLLAMA_URL = real_write, real_url
        del PROVIDERS["nope_never_called"], os.environ["LLM_PROVIDER"]
    # Template as the chosen provider: no "fallback" note.
    os.environ["LLM_PROVIDER"] = "template"
    try:
        assert FALLBACK_NOTE["fr"] not in coach(rest_payload)
    finally:
        del os.environ["LLM_PROVIDER"]

    # The CLI's quota message is a failure, never the morning message.
    import types as _types

    real_run = subprocess.run
    subprocess.run = lambda *a, **k: _types.SimpleNamespace(
        returncode=0, stdout="Claude AI usage limit reached|1791110400",
        stderr="")
    try:
        _coach_claude_cli({"language": "fr"})
        raise AssertionError("expected ProviderUnavailable")
    except ProviderUnavailable:
        pass
    finally:
        subprocess.run = real_run
    # COACH_MODEL reaches the CLI as --model.
    calls = []
    COACH_MODEL = "claude-haiku-4-5"
    subprocess.run = lambda cmd, **k: calls.append(cmd) or (
        _types.SimpleNamespace(returncode=0, stdout="x" * 400, stderr=""))
    try:
        _coach_claude_cli({"language": "fr"})
    finally:
        subprocess.run = real_run
        COACH_MODEL = ""
    assert calls[0][-2:] == ["--model", "claude-haiku-4-5"], calls
    # The OpenAI-compatible provider needs its endpoint configured.
    try:
        _coach_openai_compatible({"language": "fr"})
        raise AssertionError("expected ProviderUnavailable")
    except ProviderUnavailable as error:
        assert "OPENAI_COMPAT_BASE_URL" in str(error)

    print("llm.py: all checks passed (no live LLM call made)")
