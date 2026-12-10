"""Load a script from a skill folder (the folder names have hyphens)."""

import importlib.util
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIX = os.path.join(ROOT, "tests", "fixtures")
SKILLS_DIR = os.path.join(ROOT, ".claude", "skills")
# trader-broker stays at the repo root; every other skill lives in .claude/skills/
ROOT_SKILLS = ("trader-broker",)


def skill_dir(folder):
    return os.path.join(ROOT if folder in ROOT_SKILLS else SKILLS_DIR, folder)


def load(folder, name):
    path = os.path.join(skill_dir(folder), name + ".py")
    spec = importlib.util.spec_from_file_location("trader_" + name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
