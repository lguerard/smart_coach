#!/usr/bin/env python3
"""Bodyweight exercise ladders: variety, and a progression you can read.

Every circuit slot (``squats``, ``pushups``...) used to be one fixed
movement whose rep count grew by one per level, forever: 22 squats at
level 10 is just a longer set of the same thing, and the session looked
identical week after week. Here each slot is a **ladder** of variants
from easier to harder, with alternatives of equal difficulty:

- **Double progression** (rep slots): inside a variant, reps climb from
  the bottom to the top of a range as the level rises; at the top, the
  next level moves to the harder variant and reps go back to the bottom
  -- the bodyweight equivalent of adding load once every rep is earned.
  Time-based slots (planks, wall sit) keep adding seconds instead.
- **Variety without noise in the data**: within a rung, the alternative
  used rotates with the ISO week, so the movement changes from one week
  to the next while every session of the same week stays comparable.
- **Muscles**: every variant names the muscles it works, which feeds the
  per-muscle fatigue model (muscles.py) and the body map.
- **Garmin**: every variant carries its Garmin exercise category/name,
  so the watch shows the real movement and its muscle diagram.

French instructions for the variants that exist in the exercises
dataset by Hasan Emir Yildirim (MIT; github.com/hasaneyldrm/
exercises-dataset) are read from ``library/exercises_subset.json``,
built by ``scripts/build_exercise_subset.py``; only text metadata is
used, never the dataset's images or GIFs (those belong to Gym visual).
Names, cues and ladders here are this project's own.
"""

import datetime as dt
import json
from functools import lru_cache
from pathlib import Path
from typing import Optional

LEVEL_MIN, LEVEL_MAX = 0, 10
SUBSET_FILE = Path(__file__).parent / "library" / "exercises_subset.json"

MUSCLE_LABEL_FR = {
    "chest": "pectoraux", "shoulders": "epaules", "triceps": "triceps",
    "biceps": "biceps", "back": "dos", "lower_back": "lombaires",
    "abs": "abdos", "glutes": "fessiers", "quads": "quadriceps",
    "hamstrings": "ischios", "calves": "mollets",
}


def _v(key, name, cue, garmin, muscles=None, dataset=None, noisy=False,
       loaded=False):
    """One variant. ``muscles`` overrides the slot's when given;
    ``loaded`` marks a kettlebell move, whose name then carries the
    weight from Settings."""
    return {"key": key, "name": name, "cue": cue, "garmin": garmin,
            "muscles": muscles, "dataset": dataset, "noisy": noisy,
            "loaded": loaded}


# slot -> unit, rep range (reps slots only), default muscles, and rungs
# from easiest to hardest; each rung is a list of equal alternatives.
# fmt: off
LADDERS = {
    "squats": {
        "unit": "reps", "range": (10, 20),
        "muscles": {"quads": 1.0, "glutes": 0.8, "hamstrings": 0.3},
        "rungs": [
            [_v("chair_squat", "squat sur chaise",
                "Effleure la chaise avec les fesses et releve-toi sans les "
                "mains.", ("SQUAT", "SQUAT"))],
            [_v("air_squat", "squat",
                "Pieds largeur d'epaules, descends cuisses paralleles, "
                "talons au sol.", ("SQUAT", "AIR_SQUAT")),
             _v("sumo_squat", "squat sumo",
                "Pieds tres ecartes, pointes vers l'exterieur, genoux dans "
                "l'axe des pieds.", ("SQUAT", "PLIE_SQUAT"),
                muscles={"quads": 0.8, "glutes": 1.0, "hamstrings": 0.3}),
             _v("prisoner_squat", "squat prisonnier",
                "Mains derriere la tete, coudes ouverts, buste bien droit.",
                ("SQUAT", "PRISONER_SQUAT"))],
            [_v("pause_squat", "squat pause 2 s",
                "Tiens 2 secondes en bas avant de remonter, sans rebond.",
                ("SQUAT", "SQUAT")),
             _v("jump_squat", "squat saute",
                "Descends, puis saute et reception souple, genoux flechis.",
                ("PLYO", "JUMP_SQUAT"), dataset="0514", noisy=True)],
        ],
    },
    "lunges_per_leg": {
        "unit": "reps", "range": (8, 14),
        "muscles": {"quads": 1.0, "glutes": 1.0, "hamstrings": 0.4,
                    "calves": 0.2},
        "rungs": [
            [_v("supported_lunge", "fente avant avec appui",
                "Une main sur un mur ou une chaise pour l'equilibre.",
                ("LUNGE", "LUNGE"))],
            [_v("forward_lunge", "fente avant",
                "Grand pas en avant, genou arriere pres du sol, buste "
                "droit.", ("LUNGE", "LUNGE"), dataset="3470"),
             _v("side_lunge", "fente laterale",
                "Grand pas sur le cote, fesses en arriere, l'autre jambe "
                "tendue.", ("LUNGE", "SIDE_LUNGE"),
                muscles={"quads": 0.9, "glutes": 1.0, "hamstrings": 0.3})],
            [_v("walking_lunge", "fente marchee",
                "Enchaine les fentes en avancant, sans t'arreter debout.",
                ("LUNGE", "WALKING_LUNGE"), dataset="1460"),
             _v("split_squat", "fente bulgare",
                "Pied arriere pose sur une chaise, descends droit.",
                ("SQUAT", "ELEVATED_SINGLE_LEG_SQUAT"), dataset="2368")],
        ],
    },
    "reverse_lunges_per_leg": {
        "unit": "reps", "range": (8, 14),
        "muscles": {"quads": 0.9, "glutes": 1.0, "hamstrings": 0.5},
        "rungs": [
            [_v("supported_reverse_lunge", "fente arriere avec appui",
                "Recule une jambe, une main sur un appui.", ("LUNGE", ""))],
            [_v("reverse_lunge", "fente arriere",
                "Recule une jambe, genou arriere vers le sol, poids sur le "
                "talon avant.", ("LUNGE", "")),
             _v("curtsy_lunge", "fente croisee",
                "Recule la jambe en diagonale derriere l'autre, comme une "
                "reverence.", ("LUNGE", "CURTSY_LUNGE"), dataset="3769")],
            [_v("reverse_lunge_knee", "fente arriere + montee de genou",
                "En remontant, monte le genou arriere a la hauteur de la "
                "hanche.", ("LUNGE", "")),
             _v("jump_lunge", "fente sautee",
                "Change de jambe en sautant, reception souple.",
                ("PLYO", "ALTERNATING_JUMP_LUNGE"), dataset="3582",
                noisy=True)],
        ],
    },
    "wall_sit_sec": {
        "unit": "sec", "muscles": {"quads": 1.0, "glutes": 0.4},
        "rungs": [
            [_v("wall_sit", "chaise contre mur",
                "Dos au mur, cuisses paralleles au sol, genoux au-dessus "
                "des chevilles.", ("SQUAT", "BODY_WEIGHT_WALL_SQUAT"))],
        ],
    },
    # The single-leg pair: the Thursday leg day with a kettlebell trades
    # the wall sit and the calf raises for them (training.
    # lower_body_values). Without a load they are kept for the swaps.
    "split_squat_per_leg": {
        "unit": "reps", "range": (6, 12),
        "muscles": {"quads": 1.0, "glutes": 1.0, "hamstrings": 0.3},
        "rungs": [
            [_v("supported_split_squat", "fente bulgare avec appui",
                "Dos du pied arrière posé sur une chaise, une main sur un mur. "
                "Descends droit, genou arrière vers le sol, puis pousse dans "
                "le talon avant.", ("SQUAT", "ELEVATED_SINGLE_LEG_SQUAT"))],
            [_v("bw_split_squat", "fente bulgare sans appui",
                "Pied arrière sur une chaise, mains sur les hanches. Descends "
                "en 3 s, genou avant dans l'axe du pied, buste un peu penché.",
                ("SQUAT", "ELEVATED_SINGLE_LEG_SQUAT"))],
            [_v("pause_split_squat", "fente bulgare pause 2 s",
                "La fente bulgare, 2 s tenues en bas sans poser le genou, puis "
                "remonte fort.", ("SQUAT", "ELEVATED_SINGLE_LEG_SQUAT"))],
        ],
    },
    "single_leg_deadlift_per_leg": {
        "unit": "reps", "range": (6, 12),
        "muscles": {"hamstrings": 1.0, "glutes": 1.0, "lower_back": 0.4,
                    "abs": 0.3},
        "rungs": [
            [_v("supported_single_leg_deadlift",
                "souleve de terre sur une jambe avec appui",
                "Bout des doigts sur un mur. Sur une jambe, genou un peu plié, "
                "penche le buste en reculant l'autre jambe tendue, dos plat, "
                "jusqu'à sentir l'arrière de la cuisse, puis remonte en serrant "
                "la fesse.", ("DEADLIFT", ""))],
            [_v("single_leg_deadlift", "souleve de terre sur une jambe",
                "Le même sans appui : bassin face au sol, le corps fait une "
                "planche qui bascule autour de la hanche.", ("DEADLIFT", ""))],
            [_v("pause_single_leg_deadlift",
                "souleve de terre sur une jambe pause 2 s",
                "Tiens 2 s en bas, buste à l'horizontale, sans tourner le "
                "bassin, puis remonte.", ("DEADLIFT", ""))],
        ],
    },
    "calf_raises": {
        "unit": "reps", "range": (15, 25), "muscles": {"calves": 1.0},
        "rungs": [
            [_v("calf_raise", "mollets debout",
                "Monte sur les pointes en 2 s, redescends en 2 s.",
                ("CALF_RAISE", "STANDING_CALF_RAISE"), dataset="1373")],
            [_v("step_calf_raise", "mollets sur une marche",
                "Avant du pied sur une marche, talons qui descendent sous "
                "la marche.", ("CALF_RAISE", "STANDING_CALF_RAISE"),
                dataset="1490")],
            [_v("single_calf_raise", "mollets sur une jambe",
                "Une jambe a la fois, une main sur le mur.",
                ("CALF_RAISE", "SINGLE_LEG_STANDING_CALF_RAISE"),
                dataset="1387")],
        ],
    },
    "glute_bridge": {
        "unit": "reps", "range": (12, 20),
        "muscles": {"glutes": 1.0, "hamstrings": 0.6, "lower_back": 0.3},
        "rungs": [
            [_v("glute_bridge", "pont fessier",
                "Allonge, pieds a plat, monte le bassin en serrant les "
                "fessiers.", ("HIP_RAISE", "HIP_RAISE"), dataset="3013")],
            [_v("marching_bridge", "pont fessier marche",
                "En haut du pont, leve un genou puis l'autre sans que le "
                "bassin tombe.", ("HIP_RAISE", "MARCHING_HIP_RAISE"),
                dataset="3561")],
            [_v("single_leg_bridge", "pont sur une jambe",
                "Une jambe tendue en l'air, monte sur l'autre talon.",
                ("HIP_RAISE", "SINGLE_LEG_HIP_RAISE"), dataset="3645"),
             _v("feet_up_bridge", "pont pieds sur une chaise",
                "Talons sur l'assise d'une chaise, monte le bassin.",
                ("HIP_RAISE", "HIP_RAISE"), dataset="3523")],
        ],
    },
    "pushups": {
        "unit": "reps", "range": (6, 15),
        "muscles": {"chest": 1.0, "triceps": 0.7, "shoulders": 0.6,
                    "abs": 0.3},
        "rungs": [
            [_v("incline_pushup", "pompes inclinees",
                "Mains sur une table ou le bord du canape, corps gaine.",
                ("PUSH_UP", "INCLINE_PUSH_UP"), dataset="0493"),
             _v("knee_pushup", "pompes sur les genoux",
                "Genoux au sol, ligne droite genoux-epaules.",
                ("PUSH_UP", "KNEELING_PUSH_UP"), dataset="3211")],
            [_v("pushup", "pompes",
                "Mains sous les epaules, corps en planche, poitrine au ras "
                "du sol.", ("PUSH_UP", "PUSH_UP"), dataset="0662"),
             _v("wide_pushup", "pompes mains larges",
                "Mains plus larges que les epaules.",
                ("PUSH_UP", "PUSH_UP"), dataset="1311",
                muscles={"chest": 1.0, "shoulders": 0.6, "triceps": 0.5,
                         "abs": 0.3})],
            [_v("decline_pushup", "pompes declinees",
                "Pieds sur une chaise, mains au sol.",
                ("PUSH_UP", "DECLINE_PUSH_UP"), dataset="0279",
                muscles={"chest": 1.0, "shoulders": 0.8, "triceps": 0.7,
                         "abs": 0.3}),
             _v("diamond_pushup", "pompes diamant",
                "Mains rapprochees sous la poitrine, coudes le long du "
                "corps.", ("PUSH_UP", "DIAMOND_PUSH_UP"), dataset="0283",
                muscles={"triceps": 1.0, "chest": 0.8, "shoulders": 0.5,
                         "abs": 0.3})],
        ],
    },
    "dips": {
        "unit": "reps", "range": (8, 15),
        "muscles": {"triceps": 1.0, "shoulders": 0.5, "chest": 0.4},
        "rungs": [
            [_v("bent_knee_dip", "dips sur chaise, genoux plies",
                "Mains au bord d'une chaise stable, pieds proches.",
                ("TRICEPS_EXTENSION", "BENCH_DIP"), dataset="0129")],
            [_v("straight_leg_dip", "dips sur chaise, jambes tendues",
                "Jambes tendues, talons au sol, descends coudes a 90 deg.",
                ("TRICEPS_EXTENSION", "BENCH_DIP"), dataset="0814")],
            [_v("feet_up_dip", "dips pieds sureleves",
                "Pieds sur une deuxieme chaise.",
                ("TRICEPS_EXTENSION", "BENCH_DIP"), dataset="1753")],
        ],
    },
    "superman": {
        "unit": "reps", "range": (10, 20),
        "muscles": {"lower_back": 1.0, "back": 0.5, "glutes": 0.4,
                    "shoulders": 0.2},
        "rungs": [
            [_v("bird_superman", "superman alterne",
                "A plat ventre, leve bras droit et jambe gauche, puis "
                "l'inverse.", ("HYPEREXTENSION", "SUPERMAN_FROM_FLOOR"))],
            [_v("superman", "superman",
                "A plat ventre, leve bras et jambes ensemble, regard au "
                "sol.", ("HYPEREXTENSION", "SUPERMAN_FROM_FLOOR"))],
            [_v("hold_superman", "superman tenu 2 s",
                "Comme le superman, tiens 2 s en haut a chaque repetition.",
                ("HYPEREXTENSION", "SUPERMAN_FROM_FLOOR")),
             _v("swimmer", "nageur",
                "Bras et jambes leves, battements alternes comme en "
                "crawl.", ("HYPEREXTENSION", "SUPERMAN_FROM_FLOOR"),
                dataset="3433")],
        ],
    },
    "plank_sec": {
        "unit": "sec", "muscles": {"abs": 1.0, "shoulders": 0.4,
                                   "lower_back": 0.2},
        "rungs": [
            [_v("knee_plank", "planche sur les genoux",
                "Avant-bras et genoux au sol, ventre rentre.",
                ("PLANK", "KNEELING_PLANK"))],
            [_v("plank", "planche",
                "Avant-bras au sol, corps droit des talons a la tete.",
                ("PLANK", "PLANK"))],
            [_v("shoulder_tap_plank", "planche avec touches d'epaules",
                "En planche bras tendus, touche une epaule puis l'autre "
                "sans tourner le bassin.",
                ("PLANK", "STRAIGHT_ARM_PLANK_WITH_SHOULDER_TOUCH"),
                dataset="3699")],
        ],
    },
    "side_plank_sec": {
        "unit": "sec", "muscles": {"abs": 1.0, "shoulders": 0.3,
                                   "glutes": 0.2},
        "rungs": [
            [_v("knee_side_plank", "gainage lateral sur genoux",
                "Sur l'avant-bras et le genou, bassin haut.",
                ("PLANK", "SIDE_PLANK"))],
            [_v("side_plank", "gainage lateral",
                "Sur l'avant-bras et le bord du pied, corps aligne.",
                ("PLANK", "SIDE_PLANK"))],
        ],
    },
    "mountain_climbers": {
        "unit": "reps", "muscles": {"abs": 0.8, "shoulders": 0.5,
                                    "quads": 0.4},
        "rungs": [
            [_v("slow_climber", "mountain climbers lents",
                "Ramene un genou puis l'autre, sans sauter.",
                ("PLANK", "MOUNTAIN_CLIMBER"))],
            [_v("mountain_climber", "mountain climbers",
                "Genoux vers la poitrine en alternant vite, bassin bas.",
                ("PLANK", "MOUNTAIN_CLIMBER"), dataset="0630")],
        ],
    },
    "jumping_jacks": {
        "unit": "reps", "muscles": {"calves": 0.6, "shoulders": 0.3,
                                    "quads": 0.3},
        "rungs": [
            [_v("step_jack", "jumping jacks sans saut",
                "Ecarte une jambe a la fois en levant les bras.",
                ("CARDIO", "JUMPING_JACKS"))],
            [_v("jumping_jack", "jumping jacks",
                "Saute en ecartant bras et jambes, reception souple.",
                ("CARDIO", "JUMPING_JACKS"), noisy=True)],
        ],
    },
}
# The "kettlebell" session (training.kettlebell_values), circuit A:
# 20 s on / 10 s off intervals, one kettlebell, standing -- the home
# workout the person chose -- then a squeeze press for the chest.
# Each move is a time slot. Rungs (levels 0-3, 4-7, 8-10) step together
# with the tours: with one light bell, a move gets harder by being held
# or lowered slowly, not by going faster.
# fmt: off
KETTLEBELL_SESSION = {
    "kb_woodchop_sec": {
        "unit": "sec", "muscles": {"abs": 1.0, "shoulders": 0.7,
                                   "glutes": 0.4},
        "rungs": [[_v("kb_woodchop", "rotation diagonale (woodchop)",
                      "Deux mains sur la poignee, de la hanche vers le haut "
                      "de l'epaule opposee, bras tendus ; pivote le pied "
                      "arriere. Change de cote a mi-temps.",
                      ("CHOP", "STANDING_ROTATIONAL_CHOP"), loaded=True)]],
    },
    "kb_around_world_sec": {
        "unit": "sec", "muscles": {"abs": 0.8, "shoulders": 0.6,
                                   "biceps": 0.3},
        "rungs": [[_v("kb_around_world", "tour de taille",
                      "Passe la kettlebell d'une main a l'autre autour de "
                      "la taille, bassin immobile, ventre gaine. Change de "
                      "sens a mi-temps.",
                      ("CORE", ""), loaded=True)]],
    },
    # No longer in the circuit (one waist tour is enough); kept to name
    # the sessions done with it.
    "kb_around_world_rev_sec": {
        "unit": "sec", "muscles": {"abs": 0.8, "shoulders": 0.6,
                                   "biceps": 0.3},
        "rungs": [[_v("kb_around_world_rev", "tour de taille (sens inverse)",
                      "Meme passage autour de la taille, dans l'autre sens.",
                      ("CORE", ""), loaded=True)]],
    },
    "kb_goblet_squat_sec": {
        "unit": "sec", "muscles": {"quads": 1.0, "glutes": 0.9, "abs": 0.3},
        "rungs": [[_v("kb_goblet_squat_int", "goblet squat",
                      "Kettlebell contre la poitrine, descends cuisses "
                      "paralleles, coudes entre les genoux, talons au sol.",
                      ("SQUAT", "GOBLET_SQUAT"), dataset="0534",
                      loaded=True)],
                  [_v("pause_goblet_squat", "goblet squat pause 2 s",
                      "Tiens 2 s en bas, buste droit, talons au sol, puis "
                      "remonte.", ("SQUAT", "GOBLET_SQUAT"), loaded=True)],
                  [_v("slow_goblet_squat", "goblet squat descente 3 s, pause 2 s",
                      "Descends en 3 s, tiens 2 s en bas sans te relacher, "
                      "puis remonte fort par les talons.",
                      ("SQUAT", "GOBLET_SQUAT"), loaded=True)]],
    },
    "kb_upright_row_sec": {
        "unit": "sec", "muscles": {"shoulders": 1.0, "back": 0.6,
                                   "biceps": 0.4},
        "rungs": [[_v("kb_upright_row", "tirage menton",
                      "Deux mains sur la poignee, monte la kettlebell le "
                      "long du corps jusqu'a la poitrine, coudes plus hauts "
                      "que les poignets.", ("SHRUG", "UPRIGHT_ROW"),
                      loaded=True)],
                  [_v("kb_slow_upright_row", "tirage menton descente 3 s",
                      "Monte jusqu'a la poitrine, coudes plus hauts que les "
                      "poignets, et redescends en 3 s.",
                      ("SHRUG", "UPRIGHT_ROW"), loaded=True)],
                  [_v("kb_tempo_upright_row", "tirage menton montee et descente 3 s",
                      "3 s pour monter jusqu'a la poitrine, 3 s pour "
                      "redescendre, sans elan. Si ca pince dans l'epaule, "
                      "monte moins haut.",
                      ("SHRUG", "UPRIGHT_ROW"), loaded=True)]],
    },
    "kb_curl_sec": {
        "unit": "sec", "muscles": {"biceps": 1.0, "shoulders": 0.2},
        "rungs": [[_v("kb_curl", "curl kettlebell",
                      "Mains sur les cotes de la poignee, coudes colles au "
                      "corps, monte vers la poitrine et redescends "
                      "lentement.", ("CURL", "KETTLEBELL_BICEPS_CURL"),
                      loaded=True)],
                  [_v("kb_slow_curl", "curl kettlebell descente 3 s",
                      "Coudes colles au corps : monte vers la poitrine, puis "
                      "redescends en 3 s, jusqu'aux bras tendus.",
                      ("CURL", "KETTLEBELL_BICEPS_CURL"), loaded=True)],
                  [_v("kb_pause_curl", "curl kettlebell descente 3 s, pause 2 s",
                      "Redescends en 3 s et arrete-toi 2 s a mi-hauteur, "
                      "avant-bras a l'horizontale, coudes colles au corps.",
                      ("CURL", "KETTLEBELL_BICEPS_CURL"), loaded=True)]],
    },
    # The back and the hinge circuit A lacked, so that it can be the
    # only kettlebell circuit: a one-arm row (the only pull left once
    # the upper-body day went) and the deadlift.
    "kb_deadlift_sec": {
        # On one leg: with a light bell, two legs lift it without
        # noticing. A full work time for each leg (ONE_SIDED).
        "unit": "sec", "muscles": {"hamstrings": 1.0, "glutes": 1.0,
                                   "lower_back": 0.5, "abs": 0.3},
        "rungs": [[_v("kb_supported_single_leg_deadlift",
                      "souleve de terre sur une jambe avec appui",
                      "Kettlebell dans la main opposée à la jambe d'appui, "
                      "l'autre main sur un mur. Genou un peu plié, penche le "
                      "buste en reculant l'autre jambe tendue, dos plat, la "
                      "cloche descend le long du tibia ; remonte en serrant la "
                      "fesse. Change de jambe à mi-temps.",
                      ("DEADLIFT", "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL"),
                      loaded=True)],
                  [_v("kb_single_leg_deadlift", "souleve de terre sur une jambe",
                      "Le même sans appui : bassin face au sol, la cloche "
                      "reste près de la jambe. Change de jambe à mi-temps.",
                      ("DEADLIFT", "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL"),
                      loaded=True)],
                  [_v("kb_pause_single_leg_deadlift",
                      "souleve de terre sur une jambe pause 2 s",
                      "Tiens 2 s en bas, buste à l'horizontale, sans tourner "
                      "le bassin, puis remonte. Change de jambe à mi-temps.",
                      ("DEADLIFT", "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL"),
                      loaded=True)]],
    },
    "kb_row_sec": {
        "unit": "sec", "muscles": {"back": 1.0, "biceps": 0.5,
                                   "shoulders": 0.4},
        "rungs": [[_v("kb_one_arm_row", "rowing, 1 bras",
                      "Penche en avant, dos plat, main libre en appui sur "
                      "la cuisse ou une chaise : tire la kettlebell vers "
                      "la hanche, coude pres du corps ; change de bras a "
                      "mi-temps.", ("ROW", "KETTLEBELL_ROW"), loaded=True)],
                  [_v("kb_pause_one_arm_row", "rowing, 1 bras, pause 2 s",
                      "Tiens 2 s en haut, l'omoplate serree, puis redescends "
                      "bras tendu ; change de bras a mi-temps.",
                      ("ROW", "KETTLEBELL_ROW"), loaded=True)],
                  [_v("kb_slow_one_arm_row",
                      "rowing, 1 bras, pause 2 s, descente 3 s",
                      "Tiens 2 s en haut, l'omoplate serree, puis redescends "
                      "en 3 s sans tourner le buste ; change de bras a "
                      "mi-temps.", ("ROW", "KETTLEBELL_ROW"), loaded=True)]],
    },
    # Circuit A had no chest at all: with the kettlebell standing in
    # for the upper-body day, every other week went without a push. The
    # squeeze press works the chest with a light bell -- it is the
    # squeeze between the palms that does it, not the weight.
    "kb_squeeze_press_sec": {
        "unit": "sec", "muscles": {"chest": 1.0, "triceps": 0.6,
                                   "shoulders": 0.4},
        "rungs": [[_v("kb_squeeze_press", "squeeze press au sol",
                      "Allonge sur le dos, genoux plies, kettlebell tenue "
                      "par les cotes et serree fort entre les paumes : "
                      "pousse vers le plafond sans relacher la pression, "
                      "redescends jusqu'a la poitrine.",
                      ("BENCH_PRESS", "KETTLEBELL_CHEST_PRESS"),
                      loaded=True)],
                  [_v("kb_slow_squeeze_press", "squeeze press descente 3 s",
                      "Serre fort la kettlebell entre les paumes, pousse vers "
                      "le plafond, redescends en 3 s sans relacher.",
                      ("BENCH_PRESS", "KETTLEBELL_CHEST_PRESS"), loaded=True)],
                  [_v("kb_pause_squeeze_press",
                      "squeeze press descente 3 s, pause 2 s",
                      "Redescends en 3 s et tiens 2 s juste au-dessus de la "
                      "poitrine, en serrant toujours, puis pousse.",
                      ("BENCH_PRESS", "KETTLEBELL_CHEST_PRESS"), loaded=True)]],
    },
}
# The second kettlebell circuit (training.KETTLEBELL_CIRCUITS "B"),
# alternating with the one above: the upper body and abs the first one
# barely touches -- chest and triceps (floor press, overhead
# extension, pull-over), biceps (hammer curl) and abs (Russian twist,
# sit-up press). Same 20/10 format, one kettlebell, no bench.
KETTLEBELL_SESSION_B = {
    "kb_floor_press_sec": {
        "unit": "sec", "muscles": {"chest": 1.0, "triceps": 0.8,
                                   "shoulders": 0.4},
        "rungs": [[_v("kb_floor_press_2h", "developpe couche au sol",
                      "Allonge sur le dos, genoux plies, kettlebell tenue "
                      "par les cornes au-dessus de la poitrine : descends "
                      "jusqu'a poser les coudes au sol, pousse vers le "
                      "plafond.", ("BENCH_PRESS", "KETTLEBELL_CHEST_PRESS"),
                      loaded=True)]],
    },
    "kb_russian_twist_sec": {
        "unit": "sec", "muscles": {"abs": 1.0, "shoulders": 0.2},
        "rungs": [[_v("kb_russian_twist", "rotation russe",
                      "Assis, buste incline en arriere, dos droit, pieds au "
                      "sol (leves pour plus dur), kettlebell contre le "
                      "ventre : tourne d'un cote a l'autre, le regard "
                      "suit.", ("CORE", "RUSSIAN_TWIST"), loaded=True)]],
    },
    "kb_triceps_ext_sec": {
        "unit": "sec", "muscles": {"triceps": 1.0, "shoulders": 0.3,
                                   "abs": 0.2},
        "rungs": [[_v("kb_overhead_ext", "extension triceps au-dessus de "
                      "la tete",
                      "Debout, ventre gaine, kettlebell tenue par les "
                      "cornes derriere la tete, coudes vers le plafond : "
                      "tends les bras, seuls les avant-bras bougent.",
                      ("TRICEPS_EXTENSION",
                       "OVERHEAD_DUMBBELL_TRICEPS_EXTENSION"), loaded=True)],
                  [_v("kb_slow_overhead_ext", "extension triceps au-dessus de "
                      "la tete, descente 3 s",
                      "Coudes vers le plafond et pres de la tete : tends les "
                      "bras, puis laisse descendre derriere la tete en 3 s.",
                      ("TRICEPS_EXTENSION",
                       "OVERHEAD_DUMBBELL_TRICEPS_EXTENSION"), loaded=True)],
                  [_v("kb_pause_overhead_ext", "extension triceps au-dessus de "
                      "la tete, descente 3 s, pause 2 s",
                      "Descends derriere la tete en 3 s, tiens 2 s en bas "
                      "sans bouger les coudes, puis tends les bras.",
                      ("TRICEPS_EXTENSION",
                       "OVERHEAD_DUMBBELL_TRICEPS_EXTENSION"), loaded=True)]],
    },
    "kb_pullover_sec": {
        "unit": "sec", "muscles": {"chest": 0.8, "back": 0.7, "abs": 0.5,
                                   "triceps": 0.3},
        "rungs": [[_v("kb_pullover", "pull-over au sol",
                      "Allonge, genoux plies, kettlebell tenue par les "
                      "cornes bras presque tendus au-dessus de la "
                      "poitrine : descends-la derriere la tete sans "
                      "cambrer, ramene-la en serrant les pectoraux.",
                      ("TRICEPS_EXTENSION",
                       "LYING_DUMBBELL_PULLOVER_TO_EXTENSION"), loaded=True)]],
    },
    "kb_hammer_curl_sec": {
        "unit": "sec", "muscles": {"biceps": 1.0, "shoulders": 0.1},
        "rungs": [[_v("kb_hammer_curl", "curl marteau, 1 bras",
                      "Kettlebell tenue par la poignee, pouce vers le haut, "
                      "coude colle au corps : monte et redescends "
                      "lentement. Change de bras a mi-temps.",
                      ("CURL", "DUMBBELL_HAMMER_CURL"), loaded=True)]],
    },
    "kb_situp_press_sec": {
        "unit": "sec", "muscles": {"abs": 1.0, "shoulders": 0.3,
                                   "triceps": 0.3},
        "rungs": [[_v("kb_situp_press", "releve de buste avec poussee",
                      "Allonge, kettlebell contre la poitrine : remonte le "
                      "buste et pousse la kettlebell vers le plafond en "
                      "haut, redescends lentement. Plus facile : crunch "
                      "simple, kettlebell contre la poitrine.",
                      ("SIT_UP", "KETTLEBELL_SIT_UP"), loaded=True)]],
    },
}
# fmt: on
LADDERS.update(KETTLEBELL_SESSION)
LADDERS.update(KETTLEBELL_SESSION_B)

# Moves done one side after the other. In a timed place of the
# kettlebell circuits they get a full work time per side: sharing one
# left each arm about ten seconds of rowing a tour.
ONE_SIDED = {
    "kb_one_arm_row", "kb_pause_one_arm_row", "kb_slow_one_arm_row",
    "one_arm_row", "kb_hammer_curl",
    "kb_supported_single_leg_deadlift", "kb_single_leg_deadlift",
    "kb_pause_single_leg_deadlift",
    "kb_supported_split_squat", "goblet_split_squat", "pause_goblet_split_squat",
    "kb_floor_press", "kneeling_press", "standing_press",
}


def is_one_sided(slot: str, key: str) -> bool:
    """Whether this move, in this place, takes a work time per side (its
    amount is then both sides together)."""
    return key in ONE_SIDED and (
        slot in KETTLEBELL_SESSION or slot in KETTLEBELL_SESSION_B)


def put_move(values: dict, slot: str, variant: dict) -> dict:
    """``values`` with ``variant`` in ``slot``: the amount and the length
    follow when a move done one side after the other (two work times)
    takes the place of one that is not, or the other way round."""
    was = bool(((values.get("variants") or {}).get(slot) or {}).get("sides"))
    now = bool(variant.get("sides"))
    out = {**values, "variants": {**(values.get("variants") or {}), slot: variant}}
    if was != now and slot.endswith("_sec") and slot in values:
        out[slot] = values[slot] * 2 if now else values[slot] // 2
        if "duration_min" in out:
            out["duration_min"] = max(1, round(out["duration_min"] + (
                values.get("rounds") or 1) * (out[slot] - values[slot]) / 60))
    return out

# How to do each move of the kettlebell circuit, in full: the position,
# the movement, the breathing and the mistake to avoid. The one-line
# cues above were too short to learn a move from (shown on Today and on
# the Programme page; the watch keeps the name).
DETAILED_CUES = {
    "kb_woodchop": (
        "Debout, pieds un peu plus larges que les épaules, kettlebell à deux "
        "mains par la poignée. Pars près de la hanche gauche, genoux fléchis, "
        "puis monte en diagonale, bras tendus, jusqu'au-dessus de l'épaule "
        "droite en pivotant sur le pied arrière ; redescends en contrôlant. "
        "Le mouvement vient des hanches et du buste, pas des bras. Change de "
        "côté à mi-temps."),
    "kb_around_world": (
        "Debout, pieds largeur de hanches, genoux souples, ventre serré. "
        "Passe la kettlebell de la main droite à la main gauche devant toi, "
        "puis de la gauche à la droite derrière le dos : elle tourne autour "
        "de la taille. Change de sens à mi-temps. Le bassin ne bouge pas, ce "
        "sont les abdos qui le tiennent. Respire normalement."),
    "kb_around_world_rev": (
        "Le même tour de taille dans l'autre sens : de la main gauche à la "
        "main droite devant toi, puis de la droite à la gauche derrière le "
        "dos. Bassin immobile, ventre serré, regard devant."),
    "kb_goblet_squat_int": (
        "Kettlebell contre la poitrine, tenue par les cornes, coudes vers le "
        "bas. Pieds un peu plus larges que les épaules, pointes légèrement "
        "ouvertes. Descends en poussant les fesses en arrière jusqu'aux "
        "cuisses parallèles (ou aussi bas que possible), dos droit, talons au "
        "sol, coudes entre les genoux ; remonte en poussant dans les talons. "
        "Inspire en descendant, souffle en remontant."),
    "kb_deadlift": (
        "Pieds largeur de hanches, kettlebell au sol entre les pieds. Pousse "
        "les fesses en arrière, genoux légèrement fléchis, dos plat, et "
        "attrape la poignée à deux mains. Redresse-toi en poussant les "
        "hanches vers l'avant et en serrant les fessiers, puis redescends "
        "lentement de la même façon. Le dos ne s'arrondit jamais : s'il le "
        "fait, descends moins bas."),
    "kb_one_arm_row": (
        "Un pied en avant, la main du même côté en appui sur la cuisse ou une "
        "chaise, buste penché à 45° environ, dos plat. Kettlebell dans "
        "l'autre main, bras tendu. Tire-la vers la hanche, coude près du "
        "corps, en serrant l'omoplate, puis redescends doucement. Change de "
        "bras à mi-temps."),
    "kb_upright_row": (
        "Debout, kettlebell à deux mains par la poignée devant les cuisses. "
        "Monte-la le long du corps jusqu'au bas de la poitrine, coudes vers "
        "l'extérieur et plus hauts que les poignets, puis redescends "
        "lentement. Épaules basses, loin des oreilles ; si ça pince dans "
        "l'épaule, monte moins haut."),
    "kb_curl": (
        "Debout, kettlebell tenue par les côtés de la poignée, bras tendus "
        "devant les cuisses. Coudes collés au corps, monte-la vers la "
        "poitrine en pliant seulement les coudes, puis redescends en 2 "
        "secondes. Ne balance pas le buste pour t'aider."),
    "kb_overhead_ext": (
        "Un exercice de force pour les triceps, pas un étirement : on tend "
        "les bras. Debout, ventre serré, kettlebell tenue par les cornes "
        "derrière la tête, coudes pointés vers le plafond et près de la "
        "tête. Tends les bras vers le haut, puis laisse redescendre derrière "
        "la tête en contrôlant : seuls les avant-bras bougent."),
    "kb_squeeze_press": (
        "Allongé sur le dos, genoux pliés, pieds au sol. Kettlebell tenue "
        "par les côtés et serrée fort entre les paumes au-dessus de la "
        "poitrine. Pousse vers le plafond sans relâcher la pression, puis "
        "redescends jusqu'à frôler la poitrine. Souffle en poussant, inspire "
        "en descendant ; c'est le serrage qui fait travailler les pectoraux."),
}
for _ladder in LADDERS.values():
    for _rung in _ladder["rungs"]:
        for _variant in _rung:
            _variant["cue"] = DETAILED_CUES.get(_variant["key"], _variant["cue"])

# With one kettlebell, these slots swap to loaded ladders. The hinge
# (swing, deadlift) replaces the glute bridge, and a row and a press
# replace the superman and the chair dips -- the bodyweight circuits had
# no real pulling movement at all, which is what one kettlebell fixes
# best. Same double progression: with a single weight, reps climb a
# range and the next rung is a harder way to move the same bell.
# fmt: off
KETTLEBELL_LADDERS = {
    "squats": {
        "unit": "reps", "range": (8, 15),
        "muscles": {"quads": 1.0, "glutes": 0.9, "abs": 0.3},
        "rungs": [
            [_v("goblet_squat", "goblet squat",
                "Kettlebell tenue contre la poitrine, coudes entre les "
                "genoux en bas.", ("SQUAT", "GOBLET_SQUAT"),
                dataset="0534"),
             _v("sumo_goblet_squat", "goblet squat sumo",
                "Pieds très écartés, pointes vers l'extérieur, kettlebell "
                "tenue bras tendus entre les jambes ; descends buste droit, "
                "genoux dans l'axe des pieds.",
                ("SQUAT", "WIDE_STANCE_GOBLET_SQUAT"),
                muscles={"quads": 0.8, "glutes": 1.0, "abs": 0.3})],
            [_v("pause_goblet_squat", "goblet squat pause 2 s",
                "Tiens 2 s en bas, buste droit, puis remonte.",
                ("SQUAT", "GOBLET_SQUAT"))],
            [_v("front_squat_kb", "squat kettlebell en rack",
                "Kettlebell posee sur l'avant-bras, contre l'epaule ; "
                "change de cote a chaque serie.",
                ("SQUAT", "KETTLEBELL_SQUAT"), dataset="0533")],
        ],
    },
    # Sideways on purpose: the leg day already goes forward and back
    # (goblet squat, Bulgarian split squat); a lunge to the side works the
    # inner thighs and the glutes' sides the rest of the week never does.
    "lunges_per_leg": {
        "unit": "reps", "range": (6, 12),
        "muscles": {"glutes": 1.0, "quads": 0.8, "hamstrings": 0.3},
        "rungs": [
            [_v("goblet_side_lunge", "fente laterale goblet",
                "Kettlebell contre la poitrine. Grand pas sur le côté, fesses "
                "en arrière sur la jambe qui plie, l'autre jambe tendue, pieds "
                "à plat ; pousse pour revenir au centre.",
                ("LUNGE", "DUMBBELL_SIDE_LUNGE"))],
            [_v("goblet_curtsy_lunge", "fente croisee goblet",
                "Kettlebell contre la poitrine. Recule une jambe en diagonale "
                "derrière l'autre, comme une révérence, genou avant dans l'axe "
                "du pied ; remonte par le talon avant.",
                ("LUNGE", "WEIGHTED_CURTSY_LUNGE")),
             _v("pause_goblet_side_lunge", "fente laterale goblet pause 2 s",
                "La fente latérale goblet, 2 s tenues en bas, puis remonte "
                "fort.", ("LUNGE", "DUMBBELL_SIDE_LUNGE"))],
            [_v("goblet_side_curtsy_lunge", "fente laterale + croisee goblet",
                "Kettlebell contre la poitrine : une fente latérale, retour au "
                "centre, puis une fente croisée de la même jambe ; les deux "
                "comptent pour une répétition.",
                ("LUNGE", "WEIGHTED_SIDE_AND_CROSSOVER_LUNGE"))],
        ],
    },
    "glute_bridge": {
        "unit": "reps", "range": (10, 20),
        "muscles": {"glutes": 1.0, "hamstrings": 1.0, "lower_back": 0.7},
        "rungs": [
            # A bridge first, not a deadlift: the single-leg deadlift
            # already teaches the hinge on the same day.
            [_v("kb_hip_bridge", "pont fessier kettlebell",
                "Allongé sur le dos, genoux pliés, la kettlebell posée sur le "
                "bassin, tenue à deux mains. Monte le bassin en serrant les "
                "fesses, tiens 1 s en haut, redescends lentement.",
                ("HIP_RAISE", "WEIGHTED_HIP_RAISE"),
                muscles={"glutes": 1.0, "hamstrings": 0.6, "lower_back": 0.2})],
            [_v("kb_swing", "swing kettlebell",
                "Le mouvement part des hanches, pas des bras : la cloche "
                "monte a hauteur de poitrine.",
                ("HIP_RAISE", "KETTLEBELL_SWING"), dataset="0549")],
            [_v("single_arm_swing", "swing a une main",
                "Comme le swing, une main a la fois ; change a chaque "
                "serie.", ("HIP_SWING", "SINGLE_ARM_KETTLEBELL_SWING"))],
        ],
    },
    "split_squat_per_leg": {
        "unit": "reps", "range": (6, 12),
        "muscles": {"quads": 1.0, "glutes": 1.0, "hamstrings": 0.3},
        "rungs": [
            [_v("kb_supported_split_squat", "fente bulgare kettlebell avec appui",
                "Pied arrière sur une chaise, kettlebell dans la main du côté de "
                "la jambe arrière, l'autre main sur un mur. Descends en 3 s, "
                "genou arrière vers le sol, pousse dans le talon avant.",
                ("LUNGE", "DUMBBELL_BULGARIAN_SPLIT_SQUAT"))],
            [_v("goblet_split_squat", "fente bulgare goblet",
                "Kettlebell tenue contre la poitrine, pied arrière sur une "
                "chaise. Descends en 3 s, buste droit, remonte par le talon "
                "avant.", ("LUNGE", "DUMBBELL_BULGARIAN_SPLIT_SQUAT"))],
            [_v("pause_goblet_split_squat", "fente bulgare goblet pause 2 s",
                "La fente bulgare goblet, 2 s tenues en bas sans poser le "
                "genou, puis remonte fort.",
                ("LUNGE", "DUMBBELL_BULGARIAN_SPLIT_SQUAT"))],
        ],
    },
    "single_leg_deadlift_per_leg": {
        "unit": "reps", "range": (6, 12),
        "muscles": {"hamstrings": 1.0, "glutes": 1.0, "lower_back": 0.4,
                    "abs": 0.3},
        "rungs": [
            [_v("kb_supported_single_leg_deadlift",
                "souleve de terre sur une jambe avec appui",
                "Kettlebell dans la main opposée à la jambe d'appui, l'autre "
                "main sur un mur. Genou un peu plié, penche le buste en "
                "reculant l'autre jambe tendue, dos plat, la cloche descend le "
                "long du tibia ; remonte en serrant la fesse.",
                ("DEADLIFT", "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL"))],
            [_v("kb_single_leg_deadlift", "souleve de terre sur une jambe",
                "Le même sans appui : bassin face au sol, la cloche reste "
                "près de la jambe.",
                ("DEADLIFT", "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL"))],
            [_v("kb_pause_single_leg_deadlift",
                "souleve de terre sur une jambe pause 2 s",
                "Tiens 2 s en bas, buste à l'horizontale, sans tourner le "
                "bassin, puis remonte.",
                ("DEADLIFT", "SINGLE_LEG_ROMANIAN_DEADLIFT_WITH_DUMBBELL"))],
        ],
    },
    "dips": {
        "unit": "reps", "range": (6, 12), "per": "/bras",
        "muscles": {"shoulders": 1.0, "triceps": 0.7, "chest": 0.4},
        "rungs": [
            [_v("kb_floor_press", "developpe au sol, 1 bras",
                "Allonge, coude au sol, pousse la kettlebell vers le "
                "plafond.", ("BENCH_PRESS", "KETTLEBELL_CHEST_PRESS"),
                dataset="1298",
                muscles={"chest": 1.0, "triceps": 0.7, "shoulders": 0.5})],
            [_v("kneeling_press", "developpe a genou, 1 bras",
                "Un genou au sol, fessiers serres, pousse au-dessus de la "
                "tete.", ("SHOULDER_PRESS", ""))],
            [_v("standing_press", "developpe debout, 1 bras",
                "Debout, gaine, sans cambrer.", ("SHOULDER_PRESS", ""),
                dataset="0539")],
        ],
    },
    "superman": {
        "unit": "reps", "range": (8, 15),
        "muscles": {"back": 1.0, "biceps": 0.6, "shoulders": 0.3,
                    "lower_back": 0.3},
        "rungs": [
            [_v("two_arm_row", "rowing kettlebell a deux mains",
                "Buste penche dos plat, tire la kettlebell vers le "
                "nombril.", ("ROW", "KETTLEBELL_ROW"), dataset="1345")],
            [_v("one_arm_row", "rowing kettlebell, 1 bras",
                "Une main sur une chaise, tire le coude vers la hanche ; "
                "reps par bras.", ("ROW", "KETTLEBELL_ROW"),
                dataset="0541")],
            [_v("renegade_row", "rowing en planche",
                "En planche, une main sur la poignee, tire sans tourner "
                "le bassin ; reps par bras.", ("ROW", "KETTLEBELL_ROW"),
                dataset="0521",
                muscles={"back": 1.0, "abs": 0.8, "biceps": 0.5,
                         "shoulders": 0.4})],
        ],
    },
}
# fmt: on


def equipment_for(conn, user_id: int, date: Optional[str] = None) -> dict:
    """The person's equipment from Settings (``{}`` = bodyweight only),
    and the kettlebell circuit they keep to, if only one.

    When ``date`` falls inside an active travel period marked
    ``bodyweight_only``, kettlebell equipment is omitted for that day
    and ``no_treadmill`` is set.

    Returns:
        dict: ``kettlebell_kg`` (float) when a kettlebell weight is set;
        ``kettlebell_circuits`` (``"A"`` or ``"B"``) when only one
        circuit is done; ``low_ceiling`` when nothing may go above the
        head (``LOW_CEILING``); ``treadmill_max_incline_pct``, the
        treadmill's steepest setting.
    """
    import db
    import life_modes

    out = {}
    if db.get_setting(conn, user_id, "low_ceiling") == "1":
        out["low_ceiling"] = True
    try:
        out["treadmill_max_incline_pct"] = int(float(
            (db.get_setting(conn, user_id, "treadmill_max_incline_pct")
             or db.DEFAULT_SETTINGS["treadmill_max_incline_pct"]).replace(",", ".")))
    except ValueError:
        pass
    if date:
        travel = life_modes.active_travel(conn, user_id, date)
        if travel and travel.get("bodyweight_only"):
            # No treadmill either: a walk outside (training.treadmill_values).
            return {**out, "no_treadmill": True}
    only = (db.get_setting(conn, user_id, "kettlebell_circuits")
            or db.DEFAULT_SETTINGS["kettlebell_circuits"])
    if only in ("A", "B"):
        out["kettlebell_circuits"] = only
    raw = (db.get_setting(conn, user_id, "kettlebell_kg") or "").strip()
    try:
        weight = float(raw.replace(",", "."))
    except ValueError:
        return out
    if weight > 0:
        out["kettlebell_kg"] = weight
    return out


# A low ceiling (Settings): nothing goes up above the head. The moves
# that would are replaced by one working the same muscles low, or keep
# their key with a lower end point.
_LOW_TRICEPS_CUE = (
    "Allongé sur le dos, genoux pliés, kettlebell tenue par les cornes, bras "
    "tendus au-dessus de la poitrine. Plie seulement les coudes pour descendre "
    "la kettlebell derrière la tête jusqu'à frôler le sol, puis tends les bras. "
    "Coudes serrés, pointés vers le plafond ; les épaules ne bougent pas.")
LOW_CEILING = {
    "kneeling_press": _v(
        "pike_pushup", "pompes piquees",
        "Mains au sol, fesses hautes (le corps en V à l'envers). Plie les coudes "
        "pour amener le haut du crâne vers le sol entre les mains, puis repousse. "
        "Les épaules poussent à la verticale, sans rien lever au-dessus de la tête.",
        ("PUSH_UP", "PIKE_PUSH_UP"),
        {"shoulders": 1.0, "triceps": 0.6, "chest": 0.3}) | {"bodyweight": True},
    "standing_press": _v(
        "pike_pushup_elevated", "pompes piquees pieds sureleves",
        "Les pompes piquées, pieds sur une chaise : le buste est plus vertical, "
        "les épaules portent plus. Descends lentement, repousse fort.",
        ("PUSH_UP", "PIKE_PUSH_UP"),
        {"shoulders": 1.0, "triceps": 0.6, "chest": 0.2}) | {"bodyweight": True},
    "kb_overhead_ext": _v(
        "kb_lying_ext", "extension triceps allonge", _LOW_TRICEPS_CUE,
        ("TRICEPS_EXTENSION", "DUMBBELL_LYING_TRICEPS_EXTENSION"),
        {"triceps": 1.0, "shoulders": 0.2}, loaded=True),
    "kb_slow_overhead_ext": _v(
        "kb_slow_lying_ext", "extension triceps allonge descente 3 s",
        "La même extension allongée : descends la kettlebell derrière la tête en "
        "3 s, seuls les coudes plient, puis tends les bras.",
        ("TRICEPS_EXTENSION", "DUMBBELL_LYING_TRICEPS_EXTENSION"),
        {"triceps": 1.0, "shoulders": 0.2}, loaded=True),
    "kb_pause_overhead_ext": _v(
        "kb_pause_lying_ext", "extension triceps allonge descente 3 s, pause 2 s",
        "Descends en 3 s, tiens 2 s en bas sans poser la kettlebell, coudes "
        "serrés, puis tends les bras.",
        ("TRICEPS_EXTENSION", "DUMBBELL_LYING_TRICEPS_EXTENSION"),
        {"triceps": 1.0, "shoulders": 0.2}, loaded=True),
}
# Same move, a lower end point.
LOW_CEILING_CUES = {
    "kb_woodchop": (
        "Debout, kettlebell à deux mains par la poignée. Pars près de la hanche "
        "gauche, genoux fléchis, puis monte en diagonale jusqu'à hauteur des "
        "yeux seulement, bras tendus, en pivotant sur le pied arrière ; "
        "redescends en contrôlant. Change de côté à mi-temps."),
    "jumping_jack": "Saute en écartant les jambes, bras écartés à l'horizontale "
                    "(pas au-dessus de la tête), réception souple.",
    "step_jack": "Écarte une jambe à la fois, bras écartés à l'horizontale.",
}


@lru_cache(maxsize=None)
def _low_ceiling_ladder(slot: str, loaded: bool) -> dict:
    base = KETTLEBELL_LADDERS[slot] if loaded else LADDERS[slot]
    rungs = []
    for rung in base["rungs"]:
        rungs.append([
            LOW_CEILING.get(v["key"]) or (
                {**v, "cue": LOW_CEILING_CUES[v["key"]]} if v["key"] in LOW_CEILING_CUES
                else v)
            for v in rung])
    return {**base, "rungs": rungs}


def ladder(slot: str, equipment: Optional[dict] = None) -> dict:
    """The ladder a slot follows with this equipment (and ceiling)."""
    loaded = bool(equipment and equipment.get("kettlebell_kg")
                  and slot in KETTLEBELL_LADDERS)
    if equipment and equipment.get("low_ceiling"):
        return _low_ceiling_ladder(slot, loaded)
    return KETTLEBELL_LADDERS[slot] if loaded else LADDERS[slot]


def _subset() -> dict:
    """The MIT dataset excerpt, by dataset id ({} when not built)."""
    try:
        return json.loads(SUBSET_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _bands(rungs: int) -> list[range]:
    """Split levels 0..10 into ``rungs`` contiguous bands."""
    levels = LEVEL_MAX - LEVEL_MIN + 1
    size, extra = divmod(levels, rungs)
    bands, start = [], LEVEL_MIN
    for index in range(rungs):
        width = size + (1 if index < extra else 0)
        bands.append(range(start, start + width))
        start += width
    return bands


def _clamp(level: int) -> int:
    return max(LEVEL_MIN, min(LEVEL_MAX, int(level)))


def rung_for(
    slot: str, level: int, equipment: Optional[dict] = None,
) -> tuple[int, range]:
    """Which rung a level falls on, and that rung's level band."""
    bands = _bands(len(ladder(slot, equipment)["rungs"]))
    level = _clamp(level)
    for index, band in enumerate(bands):
        if level in band:
            return index, band
    return len(bands) - 1, bands[-1]


def reps_for(
    slot: str, level: int, equipment: Optional[dict] = None,
) -> Optional[int]:
    """Double progression: reps climb the range inside a rung.

    Returns:
        int | None: Reps for a rep slot with a range; None for time
        slots and rep slots without a range (their count stays the
        session's own linear formula).
    """
    lad = ladder(slot, equipment)
    if lad["unit"] != "reps" or "range" not in lad:
        return None
    low, high = lad["range"]
    _, band = rung_for(slot, level, equipment)
    if len(band) == 1:
        return high
    position = (_clamp(level) - band.start) / (len(band) - 1)
    return round(low + (high - low) * position)


def variant_for(
    slot: str, level: int, date: Optional[str] = None,
    equipment: Optional[dict] = None,
) -> dict:
    """The variant for this level, rotated by ISO week among equals.

    Parameters:
        slot (str): Circuit slot key.
        level (int): Session level.
        date (str | None): ISO date; picks the weekly alternative.
            None always picks the first, so callers without a date
            (tests, a level edit) stay deterministic.

    Returns:
        dict: The variant, with ``muscles`` resolved and ``rung``,
        ``rungs`` and the French ``instructions`` when known.
    """
    lad = ladder(slot, equipment)
    index, _ = rung_for(slot, level, equipment)
    rung = lad["rungs"][index]
    week = dt.date.fromisoformat(date).isocalendar()[1] if date else 0
    variant = dict(rung[week % len(rung)])
    variant["muscles"] = variant["muscles"] or lad["muscles"]
    variant["rung"], variant["rungs"] = index, len(lad["rungs"])
    variant["per"] = lad.get("per", "")
    loaded_ladder = bool(equipment and equipment.get("kettlebell_kg")
                         and slot in KETTLEBELL_LADDERS)
    if equipment and equipment.get("kettlebell_kg") and (
        (loaded_ladder and not variant.get("bodyweight")) or variant.get("loaded")
    ):
        # A loaded variant names its weight: "goblet squat (12 kg)".
        variant["name"] = (
            f"{variant['name']} ({equipment['kettlebell_kg']:g} kg)"
        )
    if variant["dataset"]:
        record = _subset().get(variant["dataset"])
        if record and record.get("instructions_fr"):
            variant["instructions"] = record["instructions_fr"]
    return variant


# Moves outside a slot's own family that can still take its place in
# the circuit, same time on, same spot (Programme "Remplacer"): the
# swing in place of the woodchop, as many do it.
_SWING_MUSCLES = {"glutes": 1.0, "hamstrings": 1.0, "lower_back": 0.6,
                  "abs": 0.4, "shoulders": 0.2}
EXTRA_ALTERNATIVES = {
    "kb_woodchop_sec": [
        _v("kb_side_swing", "swing lateral",
           "Pieds écartés, genoux souples, kettlebell à deux mains par la poignée. "
           "Lance-la d'un côté à l'autre en arc de cercle, de l'extérieur d'une "
           "hanche jusqu'à hauteur d'épaule de l'autre côté : ce sont les hanches "
           "et le buste qui tournent, en pivotant sur le pied arrière, les bras "
           "suivent. Freine la cloche à chaque bout, ventre serré, dos droit.",
           ("SLEDGE_HAMMER", "LATERAL_SWING"),
           {"abs": 1.0, "shoulders": 0.6, "glutes": 0.5, "back": 0.3}, loaded=True),
        _v("kb_swing", "swing kettlebell",
           "Pieds un peu plus larges que les hanches, kettlebell à deux mains. "
           "Pousse les fesses en arrière, la kettlebell passe entre les cuisses, "
           "puis donne un coup de hanches sec : c'est lui qui la fait monter, à "
           "hauteur de poitrine, pas plus haut. Bras détendus, dos plat, fessiers "
           "serrés en haut ; souffle à chaque montée.",
           ("HIP_RAISE", "KETTLEBELL_SWING"), _SWING_MUSCLES, loaded=True),
        _v("single_arm_swing", "swing a une main",
           "Le même swing, une main à la fois ; change de main à mi-temps. "
           "Les épaules restent de face, ne te laisse pas tourner.",
           ("HIP_SWING", "SINGLE_ARM_KETTLEBELL_SWING"), _SWING_MUSCLES, loaded=True),
    ],
    "kb_deadlift_sec": [
        _v("kb_deadlift", "souleve de terre", DETAILED_CUES["kb_deadlift"],
           ("DEADLIFT", "KETTLEBELL_DEADLIFT"),
           {"hamstrings": 1.0, "glutes": 1.0, "lower_back": 0.8, "back": 0.4,
            "quads": 0.3}, loaded=True),
    ],
}
# One "around the world" is enough as a warm-up. In the other place,
# the woodchop (a real trunk rotation) or the classic swing, front to
# back (the hips and the back of the thighs, a little cardio).
for _slot in ("kb_around_world_sec", "kb_around_world_rev_sec"):
    EXTRA_ALTERNATIVES[_slot] = [LADDERS["kb_woodchop_sec"]["rungs"][0][0],
                                 EXTRA_ALTERNATIVES["kb_woodchop_sec"][1]]


def alternatives(slot: str, equipment: Optional[dict] = None) -> list[dict]:
    """Every move of this slot's family, easiest first, once each, then
    the moves that may take its place (``EXTRA_ALTERNATIVES``): what a
    move can be replaced by (``custom_moves`` swaps, the guided
    session's "autre exercice")."""
    seen, out = set(), []
    rungs = ladder(slot, equipment)["rungs"]
    for index, rung in enumerate(rungs):
        for variant in rung:
            if variant["key"] not in seen:
                seen.add(variant["key"])
                out.append({**variant, "rung": index})
    low = bool(equipment and equipment.get("low_ceiling"))
    for variant in EXTRA_ALTERNATIVES.get(slot, []):
        if variant["key"] not in seen:
            seen.add(variant["key"])
            cue = LOW_CEILING_CUES.get(variant["key"]) if low else None
            out.append({**variant, "rung": len(rungs) - 1, **({"cue": cue} if cue else {})})
    return out


def catalogue(equipment: Optional[dict] = None) -> list[dict]:
    """Every exercise the library knows, once each, for "Remplacer"'s
    search: ``{key, name, cue, garmin, muscles, unit, needs_bell}``.
    Without a kettlebell the kettlebell moves are left out; under a low
    ceiling the overhead ones are, and their low replacements are in.

    ``unit`` is the move's own (``reps`` or ``sec``): a timed place in a
    circuit takes any move, a place counted in repetitions takes the
    moves counted that way (``fits``).
    """
    bell = equipment.get("kettlebell_kg") if equipment else None
    low = bool(equipment and equipment.get("low_ceiling"))
    timed_circuits = set(KETTLEBELL_SESSION) | set(KETTLEBELL_SESSION_B)
    out: dict = {}

    def add(variant, unit, slot_muscles, needs_bell):
        key = variant["key"]
        if key in out or (low and key in LOW_CEILING) or (needs_bell and not bell):
            return
        name = variant["name"] + (f" ({bell:g} kg)" if needs_bell and bell else "")
        cue = (LOW_CEILING_CUES.get(key) if low else None) or variant["cue"]
        out[key] = {"key": key, "name": name, "cue": cue,
                    "garmin": list(variant["garmin"]),
                    "muscles": variant["muscles"] or slot_muscles,
                    "unit": unit, "needs_bell": needs_bell}

    for source in (LADDERS, KETTLEBELL_LADDERS):
        for slot, lad in source.items():
            for rung in lad["rungs"]:
                for variant in rung:
                    needs = (not variant.get("bodyweight")) and (
                        source is KETTLEBELL_LADDERS or slot in timed_circuits
                        or bool(variant.get("loaded")))
                    # The timed circuits' moves are counted in time there,
                    # but most are repetitions moves done for a time.
                    unit = "reps" if slot in timed_circuits else lad["unit"]
                    add(variant, unit, lad["muscles"], needs)
    for slot, extras in EXTRA_ALTERNATIVES.items():
        for variant in extras:
            add(variant, "reps", LADDERS[slot]["muscles"], bool(variant.get("loaded")))
    if low:
        for variant in LOW_CEILING.values():
            add(variant, "reps", {}, not variant.get("bodyweight"))
    return sorted(out.values(), key=lambda v: v["name"])


def fits(slot: str, entry: dict, equipment: Optional[dict] = None) -> bool:
    """Whether a catalogue move can take this place: a timed place takes
    any move, one counted in repetitions only the moves counted so."""
    return ladder(slot, equipment)["unit"] == "sec" or entry["unit"] == "reps"


def variant_by_key(slot: str, key: str, equipment: Optional[dict] = None) -> Optional[dict]:
    """A move for this place, in ``session_variants``' shape: one of the
    slot's family first, else any move of the catalogue that fits.
    None for a place no programme has (a forged form)."""
    if slot not in LADDERS and slot not in KETTLEBELL_LADDERS:
        return None
    lad = ladder(slot, equipment)
    found = next((v for v in alternatives(slot, equipment) if v["key"] == key), None)
    if found is None:
        entry = next((v for v in catalogue(equipment) if v["key"] == key), None)
        if entry is None or not fits(slot, entry, equipment):
            return None
        return {"key": entry["key"], "name": entry["name"], "cue": entry["cue"],
                "garmin": entry["garmin"], "muscles": entry["muscles"] or lad["muscles"],
                "swapped": True,
                **({"sides": True} if is_one_sided(slot, key) else {})}
    for variant in alternatives(slot, equipment):
        if variant["key"] == key:
            name = variant["name"]
            bell = equipment.get("kettlebell_kg") if equipment else None
            if bell and ((slot in KETTLEBELL_LADDERS and not variant.get("bodyweight"))
                         or variant.get("loaded")):
                name = f"{name} ({bell:g} kg)"
            return {"key": variant["key"], "name": name, "cue": variant["cue"],
                    "garmin": list(variant["garmin"]),
                    "muscles": variant["muscles"] or lad["muscles"], "swapped": True,
                    **({"sides": True} if is_one_sided(slot, key) else {})}
    return None


def next_step(
    slot: str, level: int, equipment: Optional[dict] = None,
) -> Optional[str]:
    """What the next rung is, for the 'why this number' line."""
    lad = ladder(slot, equipment)
    index, band = rung_for(slot, level, equipment)
    if index + 1 >= len(lad["rungs"]):
        return None
    following = lad["rungs"][index + 1][0]["name"]
    if lad["unit"] == "reps" and "range" in lad:
        return (
            f"a {lad['range'][1]} reps, passage a : {following} "
            f"(niveau {band.stop})"
        )
    return f"des le niveau {band.stop} : {following}"


def describe_slot(
    slot: str, level: int, value, date: Optional[str] = None,
    equipment: Optional[dict] = None,
):
    """``(variant, plain-language line)`` for one slot at one level."""
    variant = variant_for(slot, level, date, equipment)
    lad = ladder(slot, equipment)
    unit = "s" if lad["unit"] == "sec" else ""
    per_leg = "/jambe" if slot.endswith("_per_leg") else ""
    per_side = "/cote" if slot == "side_plank_sec" else ""
    line = (
        f"{variant['name']} {value}{unit}{per_leg}{per_side}"
        f"{variant['per']}"
    )
    return variant, line


def session_variants(
    values: dict, level: int, date: Optional[str] = None,
    equipment: Optional[dict] = None,
) -> dict:
    """Variant summary per slot present in ``values``."""
    out = {}
    for slot in values:
        if slot not in LADDERS:
            continue
        variant = variant_for(slot, level, date, equipment)
        lad = ladder(slot, equipment)
        following = next_step(slot, level, equipment)
        out[slot] = {
            "key": variant["key"], "name": variant["name"],
            "cue": variant["cue"], "garmin": list(variant["garmin"]),
            "muscles": variant["muscles"],
            **({"per": variant["per"]} if variant["per"] else {}),
            **({"sides": True} if is_one_sided(slot, variant["key"]) else {}),
            **({"next": following} if following else {}),
            **({"range": list(lad["range"])} if "range" in lad else {}),
        }
    return out


def session_muscles(values: dict) -> dict:
    """Muscle weights of a whole circuit, max over its slots (0-1).

    Max, not sum: squats and lunges both hitting the quads make the
    quads the session's main muscle, not 'twice' a main muscle.
    """
    weights: dict = {}
    for slot, info in (values.get("variants") or {}).items():
        for muscle, weight in info["muscles"].items():
            weights[muscle] = max(weights.get(muscle, 0.0), weight)
    return weights


def for_muscles(
    muscles: list[str], levels: dict, minimum: float = 0.8,
    equipment: Optional[dict] = None,
) -> list[dict]:
    """Library moves that work ``muscles``, at the person's level.

    For the Corps tab: "shoulders to develop" becomes the variant of
    the shoulder-heavy slots the person can actually do now.

    Parameters:
        muscles (list[str]): Muscle keys.
        levels (dict): Session type -> level (the slot's level is the
            one of the session type using it).
        minimum (float): Weight a muscle needs in a variant to count.

    Returns:
        list[dict]: ``slot``, ``name``, ``cue``, ``muscles`` matched.
    """
    import training  # local: training imports this module

    slot_level: dict = {}
    for session_type, level in levels.items():
        if session_type == "treadmill":
            continue
        for slot in training.session_values(
            session_type, level, equipment=equipment,
        ):
            if slot in LADDERS:
                slot_level[slot] = max(slot_level.get(slot, 0), level)
    found = []
    for slot, level in sorted(slot_level.items()):
        variant = variant_for(slot, level, equipment=equipment)
        hit = [m for m in muscles if variant["muscles"].get(m, 0) >= minimum]
        if hit:
            found.append({"slot": slot, "name": variant["name"],
                          "cue": variant["cue"], "muscles": hit})
    return found


if __name__ == "__main__":
    # Bands cover every level exactly once, in order.
    for rungs in (1, 2, 3, 4):
        bands = _bands(rungs)
        assert [lvl for band in bands for lvl in band] == list(range(0, 11))
    assert reps_for("pushups", 0) == 6  # bottom of the range, rung 0
    assert reps_for("pushups", 3) == 15  # top of rung 0 (band 0-3)
    assert reps_for("pushups", 4) == 6  # next rung, back to the bottom
    assert variant_for("pushups", 3)["key"] == "incline_pushup"
    assert variant_for("pushups", 4)["key"] == "pushup"
    assert variant_for("pushups", 10)["rung"] == 2
    # Reps never go down inside a rung, and always reset at a new one.
    for slot, lad in LADDERS.items():
        if lad["unit"] == "reps" and "range" in lad:
            for lvl in range(0, 10):
                r0, r1 = rung_for(slot, lvl)[0], rung_for(slot, lvl + 1)[0]
                if r0 == r1:
                    assert reps_for(slot, lvl + 1) >= reps_for(slot, lvl)
                else:
                    assert reps_for(slot, lvl + 1) == lad["range"][0]
        else:
            assert reps_for(slot, 5) is None
    # Every variant is complete: name, cue, a Garmin category, muscles.
    for slot, lad in [*LADDERS.items(), *KETTLEBELL_LADDERS.items()]:
        assert lad["muscles"], slot
        for rung in lad["rungs"]:
            assert rung
            for variant in rung:
                assert variant["name"] and variant["cue"], variant
                assert variant["garmin"][0], variant
                for muscle in (variant["muscles"] or lad["muscles"]):
                    assert muscle in MUSCLE_LABEL_FR, muscle
    assert set(KETTLEBELL_LADDERS) <= set(LADDERS)
    # With a kettlebell: loaded ladders, the weight in the name, a row
    # instead of the superman -- and nothing changes without one.
    kb = {"kettlebell_kg": 12.0}
    assert variant_for("squats", 0, equipment=kb)["name"] == (
        "goblet squat (12 kg)")
    assert reps_for("squats", 0, kb) == 8
    assert variant_for("superman", 5, equipment=kb)["key"] == "one_arm_row"
    assert variant_for("superman", 5)["key"] == "superman"
    assert variant_for("dips", 0, equipment=kb)["per"] == "/bras"
    assert variant_for("pushups", 4, equipment=kb)["key"] == "pushup"
    assert next_step("glute_bridge", 0, kb).endswith("(niveau 4)")
    assert "swing" in next_step("glute_bridge", 0, kb)
    # Weekly rotation: same week -> same variant; another week can differ.
    monday, next_monday = "2026-10-05", "2026-10-12"
    assert variant_for("squats", 5, monday) == variant_for(
        "squats", 5, "2026-10-09")
    names = {variant_for("squats", 5, d)["name"]
             for d in ("2026-10-05", "2026-10-12", "2026-10-19")}
    assert len(names) == 3, names  # three alternatives on rung 1
    assert variant_for("squats", 5)["name"] == "squat"  # no date: first
    # The 'next' line names the harder variant, then nothing at the top.
    assert "pompes" in next_step("pushups", 2)
    assert next_step("pushups", 10) is None
    # Session muscles: max over slots.
    import training
    values = training.session_values("lower_body", 4, date=monday)
    weights = session_muscles(values)
    assert weights["quads"] == 1.0 and weights["glutes"] == 1.0, weights
    assert "chest" not in weights
    upper = session_muscles(training.session_values("upper_body", 4))
    assert upper["chest"] == 1.0 and upper["triceps"] == 1.0, upper
    assert "back" not in upper or upper["back"] < 0.8  # no real pull
    kb_upper = session_muscles(
        training.session_values("upper_body", 4, equipment=kb))
    assert kb_upper["back"] == 1.0, kb_upper  # the row fills the gap
    # Corps tab: shoulders/chest to develop -> concrete moves at level.
    moves = for_muscles(["chest"], {"upper_body": 2, "lower_body": 0})
    assert any(m["name"] == "pompes inclinees" for m in moves), moves
    assert for_muscles(["chest"], {}) == []
    # The kettlebell session's moves name the weight when it is known.
    assert variant_for("kb_curl_sec", 3)["name"] == "curl kettlebell"
    assert variant_for("kb_curl_sec", 3, equipment=kb)["name"] == (
        "curl kettlebell (12 kg)")
    # A low ceiling: no variant left goes above the head, the rest of
    # the session is the same, and the replacements carry no bell when
    # they are bodyweight.
    import training as _training

    low = {"kettlebell_kg": 8, "kettlebell_circuits": "A", "low_ceiling": True}
    for _type, _level in (("upper_body", 6), ("upper_body", 9), ("kettlebell", 5)):
        _values = _training.session_values(_type, _level, 30, "2026-11-18", low)
        _keys = {v["key"] for v in _values["variants"].values()}
        assert not _keys & set(LOW_CEILING), (_type, _level, _keys)
    _upper = _training.session_values("upper_body", 9, 30, "2026-11-18", low)
    assert _upper["variants"]["dips"]["name"] == "pompes piquees pieds sureleves", _upper
    _kb = _training.session_values("kettlebell", 5, 30, "2026-11-18", low)
    assert _kb["variants"]["kb_triceps_ext_sec"]["name"] == (
        "extension triceps allonge descente 3 s (8 kg)")
    # One side after the other: a full work time each, told by the
    # variant; a move put there or taken away takes its time with it.
    _row = _kb["variants"]["kb_row_sec"]
    assert _row["sides"] and _kb["kb_row_sec"] == 2 * _kb["kb_curl_sec"], _kb
    assert not is_one_sided("superman", "one_arm_row")  # counted in reps there
    _both = put_move(_kb, "kb_row_sec", {"key": "two_arm_row", "name": "x"})
    assert _both["kb_row_sec"] == _kb["kb_curl_sec"], _both
    assert _both["duration_min"] < _kb["duration_min"], _both
    assert put_move(_both, "kb_row_sec", _row)["kb_row_sec"] == _kb["kb_row_sec"]
    # The two-leg deadlift stays one tap away.
    assert "kb_deadlift" in {v["key"] for v in alternatives("kb_deadlift_sec", low)}
    assert "yeux" in variant_for("kb_woodchop_sec", 5, None, low)["cue"]
    # Without the setting, nothing changes.
    assert variant_for("dips", 9, None, {"kettlebell_kg": 8})["key"] == "standing_press"
    # The swing can take the woodchop's place, with its own muscles.
    _swing = variant_by_key("kb_woodchop_sec", "kb_swing", {"kettlebell_kg": 8})
    assert _swing and _swing["name"] == "swing kettlebell (8 kg)", _swing
    assert _swing["muscles"]["glutes"] == 1.0 and _swing["garmin"] == ["HIP_RAISE", "KETTLEBELL_SWING"]
    assert variant_by_key("kb_row_sec", "kb_swing") is None  # only where listed
    # The woodchop can take a "tour de taille" place, low ceiling cue too.
    _chop = variant_by_key("kb_around_world_rev_sec", "kb_woodchop",
                           {"kettlebell_kg": 8, "low_ceiling": True})
    assert _chop["name"] == "rotation diagonale (woodchop) (8 kg)" and "yeux" in _chop["cue"], _chop
    # The lateral swing first in the woodchop's place, a rotation.
    _side = variant_by_key("kb_woodchop_sec", "kb_side_swing", {"kettlebell_kg": 8})
    assert _side["name"] == "swing lateral (8 kg)" and _side["muscles"]["abs"] == 1.0
    assert alternatives("kb_woodchop_sec")[1]["key"] == "kb_side_swing"
    assert variant_by_key("kb_around_world_rev_sec", "kb_swing") is not None
    # Any move of the catalogue can take a place, when it fits: a plank in
    # a timed kettlebell place, never in one counted in repetitions.
    _kb = {"kettlebell_kg": 8}
    _cat = {v["key"]: v for v in catalogue(_kb)}
    assert "goblet_squat" in _cat and _cat["goblet_squat"]["name"] == "goblet squat (8 kg)"
    assert "goblet_squat" not in {v["key"] for v in catalogue()}  # no bell, no bell moves
    assert "standing_press" not in {v["key"] for v in catalogue({**_kb, "low_ceiling": True})}
    assert variant_by_key("kb_upright_row_sec", "pike_pushup", {**_kb, "low_ceiling": True})
    assert variant_by_key("kb_row_sec", "plank", _kb)  # timed place: a hold fits
    assert variant_by_key("squats", "plank", _kb) is None  # counted place: it does not
    assert variant_by_key("squats", "wall_sit", _kb) is None
    assert variant_by_key("", "kb_swing") is None
    assert variant_by_key("no_such_slot", "kb_swing") is None
    print("exercise_library.py: all checks passed")
