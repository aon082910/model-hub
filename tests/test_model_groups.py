"""Several files that are one model (a figure and its diorama, the 3MF and the STLs) shown as one card in the library."""
import os
import shutil
import uuid

import pytest


def _stl(n, z=0):
    # a corner no other test uses, so no file here is ever a duplicate of another test's file
    n = f"{n}.{uuid.uuid4().int % 99991:05d}"
    return (f"solid t\nfacet normal 0 0 1\n outer loop\n  vertex 0 0 {z}\n  vertex {n} 0 {z}\n  vertex 0 {n} {z}\n endloop\nendfacet\nendsolid t\n").encode()


def _models(c, **params):
    r = c.get("/api/library/models", params={"limit": 5000, **params})
    assert r.status_code == 200, r.text
    return r.json(), int(r.headers["X-Total-Count"])


@pytest.fixture()
def model_folder(authed, library_path):
    """A folder holding four files of one model, plus a lone file at the top of the library."""
    tag = uuid.uuid4().hex[:8]
    folder = os.path.join(library_path, f"Dragon {tag}")
    os.makedirs(folder)
    names = [f"figure_{tag}.stl", f"diorama_{tag}.stl", f"figure_{tag}_hollow.stl", f"diorama_{tag}_base.stl"]
    for i, name in enumerate(names):
        with open(os.path.join(folder, name), "wb") as f:
            f.write(_stl(20 + i * 7 + int(tag[:2], 16) % 5, z=i))
    lone = os.path.join(library_path, f"lone_{tag}.stl")
    with open(lone, "wb") as f:
        f.write(_stl(97 + int(tag[:2], 16) % 5, z=9))
    r = authed.post("/api/library/scan")
    assert r.status_code == 200, r.text
    rows, _ = _models(authed, q=tag)
    ids = {m["filename"]: m["id"] for m in rows}
    assert set(names) <= set(ids), ids
    yield tag, f"Dragon {tag}", [ids[n] for n in names], ids[f"lone_{tag}.stl"]
    for mid in ids.values():
        authed.delete(f"/api/library/models/{mid}")
    shutil.rmtree(folder, ignore_errors=True)       # the files too, or a later scan in another test finds them again
    os.remove(lone)


def test_a_folder_of_files_becomes_one_card(authed, model_folder):
    tag, folder, ids, lone = model_folder
    plan = authed.get("/api/families/by-folder").json()
    mine = [g for g in plan["groups"] if g["folder"] == folder]
    assert mine and mine[0]["files"] == 4 and mine[0]["name"] == folder
    assert all(g["folder"] for g in plan["groups"])          # the top of the library is never grouped

    before, total_before = _models(authed, q=tag, group_families="true")
    assert total_before == 5                                 # nothing grouped yet: every file is its own card

    done = authed.post("/api/families/by-folder", json={"folders": [folder]}).json()
    assert done == {"groups": 1, "files": 4}

    cards, total = _models(authed, q=tag, group_families="true")
    assert total == 2 and len(cards) == 2                     # the model, and the lone file
    card = next(m for m in cards if m["id"] != lone)
    assert card["group_files"] == 4 and card["group_name"] == folder
    assert "group_files" not in next(m for m in cards if m["id"] == lone)

    every, total_all = _models(authed, q=tag)
    assert total_all == 5                                     # without the option every file is still listed

    # a search that only matches a file that is not the cover still finds the model
    hits, n = _models(authed, q=f"diorama_{tag}_base", group_families="true")
    assert n == 1 and hits[0]["id"] == ids[3]

    # the file marked as the main one becomes the card
    assert authed.patch(f"/api/library/models/{ids[2]}", json={"recommended": True}).status_code == 200
    cards, _ = _models(authed, q=tag, group_families="true")
    assert ids[2] in {m["id"] for m in cards}

    page = authed.get(f"/api/library/models/{ids[0]}/full").json()
    assert sorted(m["id"] for m in page["family"]["members"]) == sorted(ids)
    assert all(m["extension"] == ".stl" for m in page["family"]["members"])

    # already one model: offered no more
    assert not [g for g in authed.get("/api/families/by-folder").json()["groups"] if g["folder"] == folder]


def test_running_it_again_adds_new_files_and_keeps_the_name(authed, model_folder, library_path):
    tag, folder, ids, lone = model_folder
    authed.post("/api/families/by-folder", json={"folders": [folder]})
    fam = authed.get(f"/api/library/models/{ids[0]}/full").json()["family"]
    authed.patch(f"/api/families/{fam['id']}", json={"name": "My dragon"})
    extra_path = os.path.join(library_path, folder, f"extra_{tag}.stl")
    with open(extra_path, "wb") as f:
        f.write(_stl(61 + int(tag[:2], 16) % 5, z=7))
    authed.post("/api/library/scan")
    extra = _models(authed, q=f"extra_{tag}")[0][0]["id"]
    try:
        assert authed.post("/api/families/by-folder", json={"folders": [folder]}).json()["groups"] == 1
        fam = authed.get(f"/api/library/models/{extra}/full").json()["family"]
        assert fam["name"] == "My dragon" and len(fam["members"]) == 5
    finally:
        authed.delete(f"/api/library/models/{extra}")
        os.remove(extra_path)


def test_a_file_grouped_with_another_folder_is_left_alone(authed, model_folder):
    tag, folder, ids, lone = model_folder
    authed.post("/api/families", json={"model_ids": [ids[0], lone]})     # by hand, across folders
    g = [g for g in authed.get("/api/families/by-folder").json()["groups"] if g["folder"] == folder][0]
    assert g["files"] == 3 and g["skipped"] == 1
    authed.post("/api/families/by-folder", json={"folders": [folder]})
    assert authed.get(f"/api/library/models/{ids[0]}/full").json()["family"]["members"][0]["id"] in (ids[0], lone)
    assert {m["id"] for m in authed.get(f"/api/library/models/{ids[0]}/full").json()["family"]["members"]} == {ids[0], lone}


def test_bad_folder_list_is_refused(authed):
    assert authed.post("/api/families/by-folder", json={"folders": "x"}).status_code == 400
