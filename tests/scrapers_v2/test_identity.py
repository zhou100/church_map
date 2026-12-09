"""Synthetic independent counterexamples; no private Muse returns or live calls."""
import copy
import hashlib
import json

import pytest

from backend.scrapers_v2.identity import check_identity, check_identity_pages

REFERENCE = {
    "name": "Example Church", "website": "https://example.org",
    "phone": "+1 (650) 555-0100",
    "address": {"streetAddress": "23 Main Street", "addressLocality": "Example City", "addressRegion": "CA"},
}
NODE = {"@type": "Church", "name": "Example Church", "url": "https://example.org/",
        "telephone": "650-555-0100", "address": REFERENCE["address"]}


def check(node=NODE, reference=REFERENCE, **kwargs):
    raw = ('<html><script type="application/ld+json">' + json.dumps(node) + '</script></html>').encode()
    return check_identity(raw, reference, source_url=kwargs.get("source_url", "https://example.org/contact"),
                          fetched_at="2026-11-03T23:00:00Z")


def test_match_is_evidence_not_worship_or_activity_verification():
    result = check()
    assert result.verdict == "match"
    assert result.address_matches is True and result.phone_matches is True
    assert result.allow_extraction
    assert "verified" not in result.report()


def test_missing_reference_fields_never_block():
    result = check(reference={"name": REFERENCE["name"], "website": REFERENCE["website"]})
    assert result.verdict == "no_comparable"
    assert result.address_matches is None and result.phone_matches is None
    assert result.allow_extraction


def test_explicit_two_channel_conflict_blocks():
    node = copy.deepcopy(NODE)
    node["address"]["streetAddress"] = "123 Main Street"
    node["telephone"] = "650-555-0199"
    result = check(node)
    assert result.verdict == "conflict"
    assert result.address_matches is False and result.phone_matches is False
    assert not result.allow_extraction


@pytest.mark.parametrize("field,value", [("telephone", "650-555-0199"),
    ("address", {"streetAddress": "123 Main Street", "addressLocality": "Example City", "addressRegion": "CA"})])
def test_office_address_or_alternate_phone_alone_does_not_block(field, value):
    result = check({**NODE, field: value})
    assert result.verdict == "no_comparable"
    assert result.allow_extraction


@pytest.mark.parametrize("node", [[], {"@type": "Organization", **{k: v for k, v in NODE.items() if k != "@type"}},
    [NODE, {**NODE, "name": "South Campus"}], {**NODE, "name": "Other Congregation"},
    {**NODE, "url": "https://vendor.example"}, {**NODE, "telephone": ["6505550100", "6505550199"], "address": []}])
def test_vendor_shared_building_multicampus_or_ambiguous_data_abstain(node):
    result = check(node)
    assert result.verdict == "no_comparable"
    assert result.allow_extraction


@pytest.mark.parametrize("street", ["Main Street", "", "PO Box 23"])
def test_incomplete_reference_address_is_unknown(street):
    reference = copy.deepcopy(REFERENCE)
    reference["address"]["streetAddress"] = street
    reference["phone"] = ""
    result = check(reference=reference)
    assert result.verdict == "no_comparable" and result.address_matches is None


def test_address_abbreviations_and_phone_country_prefix():
    node = copy.deepcopy(NODE)
    node["address"]["streetAddress"] = "23 Main St."
    node["address"]["addressRegion"] = "California"
    assert check(node).verdict == "match"


def test_malformed_or_unstructured_page_is_unknown():
    for raw in [b'<script type="application/ld+json">{broken}</script>', b'<p>23 Main Street</p>', b'\xff']:
        result = check_identity(raw, REFERENCE, source_url="https://example.org", fetched_at="2026-11-03")
        assert result.verdict == "no_comparable" and result.allow_extraction


def test_redirect_to_another_host_is_not_bound():
    assert check(source_url="https://different.example/contact").verdict == "no_comparable"


def test_changed_input_or_archive_invalidates_provenance():
    original = check()
    changed = check(reference={**REFERENCE, "phone": "6505550199"})
    assert original.reference_sha256 != changed.reference_sha256
    assert original.raw_sha256 == changed.raw_sha256
    assert check({**NODE, "telephone": "6505550199"}).raw_sha256 != original.raw_sha256


def test_report_omits_raw_private_fields():
    report = json.dumps(check().report())
    for private in [REFERENCE["name"], REFERENCE["phone"], "Main Street", "650-555-0100"]:
        assert private not in report


def test_private_manifest_reports_only_counts_and_does_not_overwrite(tmp_path, capsys):
    from scripts.check_website_identity import main
    raw = '<script type="application/ld+json">' + json.dumps(NODE) + '</script>'
    (tmp_path / "page.html").write_text(raw)
    manifest = tmp_path / "input.jsonl"
    manifest.write_text(json.dumps({"subject_id": "candidate-1", "html_path": "page.html",
        "source_url": "https://example.org", "fetched_at": "2026-11-03T23:00:00Z", "reference": REFERENCE}))
    output = tmp_path / "report.jsonl"
    args = ["--input", str(manifest), "--output", str(output)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"subjects": 1, "match": 1, "conflict": 0, "no_comparable": 0}
    report = output.read_bytes()
    assert json.loads(report)["allow_extraction"] is True
    assert main(args) == 1
    assert output.read_bytes() == report
    error = capsys.readouterr()
    assert str(output) not in error.err and REFERENCE["phone"] not in error.err


def test_duplicate_subjects_fail_without_partial_report(tmp_path, capsys):
    from scripts.check_website_identity import main
    (tmp_path / "page.html").write_text("<html></html>")
    row = json.dumps({"subject_id": "candidate-1", "html_path": "page.html", "reference": REFERENCE,
                      "source_url": "https://example.org", "fetched_at": "2026-11-03"})
    manifest, output = tmp_path / "input.jsonl", tmp_path / "report.jsonl"
    manifest.write_text(row + "\n" + row)
    assert main(["--input", str(manifest), "--output", str(output)]) == 1
    assert not output.exists()
    assert "candidate-1" not in capsys.readouterr().err


# ----- plain visible HTML and multiple pages (identity.v2) -------------------------

FETCHED = "2026-11-03T23:00:00Z"


def _plain(raw_html, reference=REFERENCE, url="https://example.org/contact"):
    raw = raw_html.encode("utf-8") if isinstance(raw_html, str) else raw_html
    return check_identity(raw, reference, source_url=url, fetched_at=FETCHED)


def _page(raw_html, url="https://example.org/contact"):
    raw = raw_html.encode("utf-8") if isinstance(raw_html, str) else raw_html
    return {"raw_html": raw, "source_url": url, "fetched_at": FETCHED}


def _footer(*, name="Example Church", street="23 Main Street", city="Example City",
            state="CA", tel="+1 650-555-0100", extra=""):
    link = f'<a href="tel:{tel}">call</a>' if tel else ""
    return (f"<html><body><h1>{name}</h1>"
            f"<footer>{name} &middot; {street}, {city} {state} &middot; {link}</footer>"
            f"{extra}</body></html>")


def test_shared_page_text_keeps_footer_and_drops_scripts():
    # identity.py and programs.py use one cleaner (html_text.page_text): 68%+
    # of church addresses/phones sit in the footer, and scripts never count.
    from backend.scrapers_v2.html_text import page_text

    text = page_text(b"<html><head><script>var nav = 1</script></head><body>"
                     b"<nav>Kids</nav><footer>Example Church 123 Main St, Fresno CA</footer></body></html>")
    assert "123 Main St, Fresno CA" in text
    assert "Kids" in text and "var nav" not in text


def test_plain_footer_address_and_tel_phone_match():
    result = _plain(_footer())
    assert result.verdict == "match"
    assert result.address_matches is True and result.phone_matches is True
    assert result.evidence_source == "plain_html"
    assert result.observed_address_count == 1 and result.observed_phone_count == 1
    assert result.name_bound is True and result.allow_extraction


def test_plain_two_channel_contradiction_blocks():
    result = _plain(_footer(street="123 Other Road", city="Other Town",
                            state="CA", tel="+1 650-555-0199"))
    assert result.verdict == "conflict"
    assert result.address_matches is False and result.phone_matches is False
    assert not result.allow_extraction


def test_plain_address_alone_different_does_not_block():
    result = _plain(_footer(street="123 Other Road", city="Other Town", state="CA"))
    assert result.verdict == "no_comparable"
    assert result.address_matches is False and result.phone_matches is True
    assert result.allow_extraction


def test_plain_phone_alone_different_does_not_block():
    result = _plain(_footer(tel="+1 650-555-0199"))
    assert result.verdict == "no_comparable"
    assert result.address_matches is True and result.phone_matches is False
    assert result.allow_extraction


def test_plain_multiple_addresses_abstains():
    result = _plain(_footer(extra="<p>Also meeting at 45 Oak Avenue, Other Town, CA</p>"))
    assert result.verdict == "no_comparable"
    assert result.reason == "multi_address_ambiguous"
    assert result.observed_address_count == 2
    assert result.address_matches is None and result.allow_extraction


def test_plain_other_state_is_recorded_not_matched():
    reference = {"name": "Music City Church", "website": "https://example.org",
                 "phone": "+1 (615) 555-0100",
                 "address": {"streetAddress": "123 Music Row", "addressLocality": "Nashville",
                             "addressRegion": "TN"}}
    result = _plain("<html><body><h1>Music City Church</h1>"
                    "<p>500 5th Avenue, New York, NY 10018</p></body></html>", reference)
    assert result.verdict == "no_comparable"
    assert result.address_matches is False
    assert result.observed_states == ("NY",)
    assert result.observed_foreign_postcode is False


@pytest.mark.parametrize("postal", ["Toronto, ON M5V 2T6", "Sydney NSW 2000"])
def test_plain_foreign_postcode_is_detected(postal):
    result = _plain(f"<html><body><h1>Example Church</h1><p>{postal}</p></body></html>")
    assert result.verdict == "no_comparable"
    assert result.observed_foreign_postcode is True
    assert result.observed_states == ()


def test_plain_house_number_boundary_23_is_not_123():
    result = _plain(_footer(street="123 Main Street", tel=""))
    assert result.verdict != "match"
    assert result.address_matches is False


def test_plain_direction_east_is_not_west():
    reference = copy.deepcopy(REFERENCE)
    reference["address"]["streetAddress"] = "23 E Main Street"
    result = _plain(_footer(street="23 W Main Street", tel=""), reference)
    assert result.verdict != "match"
    assert result.address_matches is False


def test_plain_suffix_and_state_normalization_match():
    from muse_handoff.validate_returns import street_key

    assert street_key("23 Main Street") == street_key("23 Main St.")
    result = _plain(_footer(street="23 Main St.", state="CA", tel="+1 650-555-0100"))
    assert result.verdict == "match" and result.address_matches is True


def test_plain_address_word_change_does_not_match():
    result = _plain(_footer(street="23 Main Avenue", tel=""))
    assert result.address_matches is False


def test_plain_control_characters_do_not_crash():
    raw = b"\x00\x0c" + _footer().encode("utf-8").replace(b"<h1>", b"<h1>\x00\x0c")
    result = _plain(raw)
    assert result.verdict == "match"


def test_plain_tel_link_alone_matches_phone():
    result = _plain('<html><body><h1>Example Church</h1>'
                    '<a href="tel:6505550100">call us</a></body></html>')
    assert result.verdict == "match"
    assert result.phone_matches is True and result.address_matches is None
    assert result.observed_address_count == 0 and result.observed_phone_count == 1


def test_plain_zip_and_year_are_not_phones():
    result = _plain("<html><body><h1>Example Church</h1>"
                    "<p>ZIP 90210-1234 &middot; VBS 2026 &middot; 10:00 AM</p></body></html>")
    assert result.observed_phone_count == 0
    assert result.phone_matches is None


def test_plain_unbound_site_does_not_use_contacts():
    reference = copy.deepcopy(REFERENCE)
    reference["name"] = "Grace Church"
    result = _plain("<html><body><h1>Welcome</h1>"
                    "<footer>23 Main Street, Example City CA</footer></body></html>", reference)
    assert result.verdict == "no_comparable"
    assert result.name_bound is False
    assert result.address_matches is None and result.phone_matches is None


def test_plain_report_omits_private_text():
    report = json.dumps(_plain(_footer()).report())
    for private in [REFERENCE["name"], REFERENCE["phone"], "Main Street", "650-555-0100", "Example City"]:
        assert private not in report


def test_jsonld_match_is_confirmed_by_plain_html_as_both():
    raw = (f"<html><body>{_footer()}"
           f'<script type="application/ld+json">{json.dumps(NODE)}</script></body></html>')
    result = _plain(raw)
    assert result.verdict == "match"
    assert result.evidence_source == "both"


def test_multi_page_aggregates_ordered_hashes():
    home = _page(_footer(tel=""), url="https://example.org/")
    contact = _page('<html><body><h1>Contact</h1>'
                    '<a href="tel:6505550100">call</a></body></html>',
                    url="https://example.org/contact")
    result = check_identity_pages([home, contact], REFERENCE)
    assert result.verdict == "match"
    assert result.phone_matches is True and result.address_matches is True
    assert len(result.raw_sha256_list) == 2
    assert result.raw_sha256_list[0] == hashlib.sha256(home["raw_html"]).hexdigest()
    assert result.raw_sha256 == hashlib.sha256(
        "|".join(result.raw_sha256_list).encode()).hexdigest()
    assert result.source_url == "https://example.org/"


def test_multi_page_out_of_scope_sibling_is_ignored():
    reference = copy.deepcopy(REFERENCE)
    reference["name"] = "Grace Campus Church"
    reference["website"] = "https://example.org/grace-campus/"
    inside = _page(_footer(name="Grace Campus Church", tel=""),
                   url="https://example.org/grace-campus/")
    sibling = _page(_footer(name="Other Campus", street="999 Elsewhere Road",
                            city="Other Town", tel="+1 650-555-0199"),
                    url="https://example.org/other-campus/")
    result = check_identity_pages([inside, sibling], reference)
    assert result.verdict == "match"
    assert len(result.raw_sha256_list) == 1


def test_multi_page_two_church_entities_abstain():
    raw = f'<html><body><script type="application/ld+json">{json.dumps(NODE)}</script></body></html>'
    result = check_identity_pages(
        [_page(raw, url="https://example.org/"), _page(raw, url="https://example.org/contact")],
        REFERENCE)
    assert result.verdict == "no_comparable"
    assert result.reason == "missing_or_multiple_church_entities"
    assert result.allow_extraction


def test_multi_page_manifest_counts_only_and_does_not_overwrite(tmp_path, capsys):
    from scripts.check_website_identity import main

    (tmp_path / "home.html").write_text(_footer(tel=""))
    (tmp_path / "contact.html").write_text(
        '<html><body><h1>Contact</h1><a href="tel:6505550100">call</a></body></html>')
    manifest = tmp_path / "input.jsonl"
    manifest.write_text(json.dumps({
        "subject_id": "candidate-1", "reference": REFERENCE,
        "pages": [
            {"html_path": "home.html", "source_url": "https://example.org/", "fetched_at": FETCHED},
            {"html_path": "contact.html", "source_url": "https://example.org/contact",
             "fetched_at": FETCHED},
        ]}))
    output = tmp_path / "report.jsonl"
    args = ["--input", str(manifest), "--output", str(output)]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "subjects": 1, "match": 1, "conflict": 0, "no_comparable": 0}
    report = output.read_bytes()
    assert len(json.loads(report)["raw_sha256_list"]) == 2
    assert main(args) == 1
    assert output.read_bytes() == report
    error = capsys.readouterr()
    assert str(output) not in error.err and REFERENCE["phone"] not in error.err


def test_multi_page_manifest_error_does_not_echo_private_fields(tmp_path, capsys):
    from scripts.check_website_identity import main

    (tmp_path / "home.html").write_text(_footer())
    manifest = tmp_path / "input.jsonl"
    manifest.write_text(json.dumps({
        "subject_id": "private-subject", "reference": REFERENCE,
        "pages": [
            {"html_path": "home.html", "source_url": "https://example.org/", "fetched_at": FETCHED},
            {"html_path": "missing.html", "source_url": "https://example.org/contact",
             "fetched_at": FETCHED},
        ]}))
    output = tmp_path / "report.jsonl"
    assert main(["--input", str(manifest), "--output", str(output)]) == 1
    assert not output.exists()
    error = capsys.readouterr().err
    for private in ["private-subject", "missing.html", REFERENCE["phone"], REFERENCE["name"],
                    str(output)]:
        assert private not in error


# ----- recorded redirects (synthetic) ---------------------------------------------

def _redirected(raw_html, final="https://newname.test/", requested="https://example.org/"):
    page = _page(raw_html, url=final)
    page["requested_url"] = requested
    return page


def test_recorded_redirect_to_renamed_domain_is_evaluated_as_the_site():
    home = _redirected(_footer())
    about = _page(_footer(), url="https://newname.test/about")
    result = check_identity_pages([home, about], REFERENCE)
    assert result.verdict == "match"
    assert result.address_matches is True and result.phone_matches is True
    assert result.name_bound is True
    assert result.source_url == "https://newname.test/"
    assert len(result.raw_sha256_list) == 2


def test_recorded_redirect_to_unrelated_site_stays_unbound():
    unrelated = _footer(name="Parked Domain Sales", street="9 Market Street",
                        city="Far City", state="NY", tel="+1 212-555-0100")
    result = check_identity_pages([_redirected(unrelated, final="https://parked-domains.test/")],
                                  REFERENCE)
    assert result.verdict == "no_comparable"
    assert result.name_bound is False
    assert result.address_matches is None and result.phone_matches is None
    assert result.observed_states == ("NY",)


def test_recorded_redirect_with_contradicting_contacts_is_a_conflict():
    other = _footer(street="123 Other Road", city="Other Town", tel="+1 650-555-0199")
    result = check_identity_pages([_redirected(other)], REFERENCE)
    assert result.name_bound is True
    assert result.address_matches is False and result.phone_matches is False
    assert result.verdict == "conflict"


def test_off_host_page_without_redirect_record_is_still_ignored():
    result = check_identity_pages([_page(_footer(), url="https://newname.test/")], REFERENCE)
    assert result.reason == "source_not_bound_to_reference"
    assert result.name_bound is False


def test_redirect_record_from_another_host_does_not_widen_the_site():
    page = _redirected(_footer(), requested="https://someone-else.example/")
    result = check_identity_pages([page], REFERENCE)
    assert result.reason == "source_not_bound_to_reference"


def test_recorded_redirect_jsonld_url_on_destination_host_binds():
    node = {**NODE, "url": "https://newname.test/"}
    raw = f'<html><script type="application/ld+json">{json.dumps(node)}</script></html>'
    result = check_identity_pages([_redirected(raw)], REFERENCE)
    assert result.verdict == "match" and result.evidence_source == "jsonld"


# ----- campus names, hosted pages, documents, times, several phones (identity.v3) --

def test_campus_suffix_is_stripped_before_name_binding():
    reference = {**copy.deepcopy(REFERENCE), "name": "Sunrise Church - Chino Campus",
                 "website": "https://sunrise-network.test/chino"}
    page = _page(_footer(name="Sunrise Church", tel=""), url="https://sunrise-network.test/chino")
    result = check_identity_pages([page], reference)
    assert result.name_bound is True
    assert result.address_matches is True


def test_campus_base_name_rules():
    from backend.scrapers_v2.html_text import campus_base_name

    assert campus_base_name("Brave Church - Dublin Campus", "Dublin") == "brave church"
    assert campus_base_name("Mariners Church — Irvine Campus", "Irvine") == "mariners church"
    assert campus_base_name("Saddleback Church Anaheim", "Anaheim") == "saddleback church"
    assert campus_base_name("Grace Church - Iglesia Gracia", "Fresno") == "grace church iglesia gracia"
    assert campus_base_name("Anaheim", "Anaheim") == "anaheim"


def test_joined_domain_written_on_hosted_page_binds():
    reference = {**copy.deepcopy(REFERENCE), "name": "Riverbend Harbor Church",
                 "website": "https://hosting.test/rhc-site"}
    raw = "<html><body><h1>Welcome</h1><p>RIVERBENDHARBORCHURCH.ORG</p></body></html>"
    result = check_identity_pages([_page(raw, url="https://hosting.test/rhc-site")], reference)
    assert result.name_bound is True


def test_acronym_host_label_on_hosted_page_binds_but_old_domain_does_not():
    reference = {**copy.deepcopy(REFERENCE), "name": "Valley County Korean Presbyterian Church",
                 "website": "https://www.vckpc.test/"}
    raw = "<html><body><h1>환영합니다</h1></body></html>"
    hosted = _page(raw, url="https://vckpc.blog-host.test/")
    hosted["requested_url"] = "https://www.vckpc.test/"
    assert check_identity_pages([hosted], reference).name_bound is True
    unrelated = _page(raw, url="https://shop.test/")
    unrelated["requested_url"] = "https://www.vckpc.test/"
    assert check_identity_pages([unrelated], reference).name_bound is False


def test_native_name_on_page_binds():
    reference = {**copy.deepcopy(REFERENCE), "name": "Harbor Light Korean Church",
                 "native_name": "항구 빛 교회", "website": "https://hl.test/"}
    raw = "<html><body><h1>항구빛교회</h1></body></html>"
    assert check_identity_pages([_page(raw, url="https://hl.test/")], reference).name_bound is True
    reference["native_name"] = "Harbor"  # Latin native names do not use this path
    assert check_identity_pages([_page(raw, url="https://hl.test/")], reference).name_bound is False


def test_pdf_page_is_not_comparable_not_a_mismatch():
    pdf = _page(b"%PDF-1.6 binary stream Example Church", url="https://cdn.newname.test/file.pdf")
    pdf["requested_url"] = "https://example.org/s/newsletter.pdf"
    result = check_identity_pages([pdf], REFERENCE)
    assert result.reason == "non_html_document"
    assert result.verdict == "no_comparable" and result.allow_extraction


def test_image_page_is_dropped_and_html_pages_still_count():
    image = _page(b"\xff\xd8\xff\xe0 jfif", url="https://example.org/wp-content/slide.jpeg")
    result = check_identity_pages([_page(_footer()), image], REFERENCE)
    assert result.verdict == "match"
    assert len(result.raw_sha256_list) == 1


@pytest.mark.parametrize("prefix", ["Sundays 9:30a Example City", "Worship 10:30 am",
                                    "Call (650) 555-1332", "Doors 6:00 pm location"])
def test_time_or_phone_prefix_is_not_a_house_number(prefix):
    raw = (f"<html><body><h1>Example Church</h1><footer>{prefix} 23 Main Street, "
           f"Example City CA</footer></body></html>")
    result = _plain(raw)
    assert result.address_matches is True
    assert result.observed_address_count == 1


def test_ordinal_street_is_kept_after_a_house_number():
    reference = {**copy.deepcopy(REFERENCE),
                 "address": {"streetAddress": "1004 W 15th Street", "addressLocality": "Example City",
                             "addressRegion": "CA"}}
    raw = ("<html><body><h1>Example Church</h1><footer>11:00 am 1004 W. 15th Street, "
           "Example City CA</footer></body></html>")
    assert _plain(raw, reference=reference).address_matches is True


def test_matching_phone_among_several_binds():
    extra = '<p>School <a href="tel:+16505550188">x</a> Pastor <a href="tel:+16505550177">y</a></p>'
    result = _plain(_footer(extra=extra))
    assert result.phone_matches is True
    assert result.verdict == "match"


def test_several_phones_without_the_record_phone_stay_unknown():
    extra = '<p>School <a href="tel:+16505550188">x</a></p>'
    result = _plain(_footer(tel="+1 650-555-0199", extra=extra))
    assert result.phone_matches is None


def test_matching_phone_on_multi_address_site_is_recorded():
    result = _plain(_footer(extra="<p>Also meeting at 45 Oak Avenue, Other Town, CA</p>"))
    assert result.reason == "multi_address_ambiguous"
    assert result.address_matches is None and result.phone_matches is True
    assert result.verdict == "no_comparable"


def test_labelled_address_after_a_colon_is_still_read():
    raw = ("<html><body><h1>Example Church</h1><p>地址:23 Main Street, Example City CA</p>"
           "<p>Address: 23 Main Street, Example City CA</p></body></html>")
    result = _plain(raw)
    assert result.address_matches is True


def test_name_with_trailing_city_still_binds():
    reference = {**copy.deepcopy(REFERENCE), "name": "Victory Outreach Church Example City",
                 "website": "https://vo-site.test/"}
    raw = "<html><body><h1>VICTORY OUTREACH</h1><p>EXAMPLE CITY</p></body></html>"
    assert check_identity_pages([_page(raw, url="https://vo-site.test/")],
                                reference).name_bound is True
