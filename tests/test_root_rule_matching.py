import os

import pytest

from core import config


@pytest.mark.skipif(os.name!="nt",reason="Windows path case equivalence")
def test_saved_root_rule_matches_other_case_of_same_folder(tmp_path):
    folder=tmp_path/"MixedCaseFolder"
    folder.mkdir()
    home=tmp_path/"settings"
    stored=str(folder).lower()
    config.save_index_rules(home,{"roots":{stored:{"enabled":False}}})
    assert config.rules_for_roots(home,[str(folder)])=={}


@pytest.mark.skipif(os.name!="nt",reason="Windows path case equivalence")
def test_saved_root_size_rule_matches_windows_case_variant(tmp_path):
    folder=tmp_path/"MixedCaseFolder"
    folder.mkdir()
    home=tmp_path/"settings"
    config.save_index_rules(home,{"roots":{str(folder).lower():{"max_file_mb":17,"excluded_dirs":["Temp"]}}})
    rules=config.rules_for_roots(home,[str(folder)])
    assert rules[str(folder)]["max_file_mb"]==17
    assert rules[str(folder)]["excluded_dirs"]==["Temp"]


def test_blank_root_is_rejected_instead_of_becoming_current_directory(tmp_path):
    with pytest.raises(ValueError,match="invalid root path"):
        config.save_index_rules(tmp_path,{"roots":{"   ":{"enabled":True}}})
    assert not (tmp_path/config.RULES_FILE).exists()


@pytest.mark.skipif(os.name=="nt",reason="POSIX case-sensitive paths")
def test_posix_distinct_case_folders_do_not_share_rules(tmp_path):
    upper=tmp_path/"Folder"
    lower=tmp_path/"folder"
    upper.mkdir()
    lower.mkdir()
    home=tmp_path/"settings"
    config.save_index_rules(home,{"roots":{str(lower):{"enabled":False}}})
    assert list(config.rules_for_roots(home,[str(upper),str(lower)]))==[str(upper)]


@pytest.mark.skipif(os.name!="nt",reason="Windows path case equivalence")
def test_exact_saved_root_spelling_takes_precedence_over_alias(tmp_path):
    folder=tmp_path/"Folder"
    folder.mkdir()
    home=tmp_path/"settings"
    alias=str(folder).lower()
    config.save_index_rules(home,{"roots":{alias:{"max_file_mb":5},str(folder):{"max_file_mb":17}}})
    assert config.rules_for_roots(home,[str(folder)])[str(folder)]["max_file_mb"]==17
    assert config.rules_for_roots(home,[alias])[alias]["max_file_mb"]==5
