"""The 12/30 2:30 PM meeting's booking-app tasks (0043): business seat caps, the employer as every business
student's certificate copy, the pay period, the instructor reminder schedule, every Airtable "CANCELLED - …" status,
and the instructor dashboard's renewal code."""

from __future__ import annotations

from datetime import date

from tests.test_dashboards import text_of


def test_business_bookings_are_capped_at_9_for_bls_and_12_otherwise(app):
    from app.blueprints import book
    from app import db
    with app.app_context():
        bls = db.fetch_value("SELECT id FROM course_families WHERE code = 'BLS'")
        fa = db.fetch_value("SELECT id FROM course_families WHERE code = 'FA_CPR_AED'")
        assert book._biz_cap({"course_family_id": bls}) == 9
        assert book._biz_cap({"course_family_id": fa}) == 12
        assert book._biz_max({"course_family_id": bls, "seats_left": 20}) == 9
        assert book._biz_max({"course_family_id": fa, "seats_left": 7}) == 7          # never more than are left


def test_a_business_booking_copies_every_certificate_to_the_employer(app):
    from app.blueprints import book
    from app.integrations import checkout
    q_copy = {"id": 77, "follow_up": "contact", "kind": "yes_no"}
    people = [checkout.Person("Ann", "Lee", "ann@x.test"), checkout.Person("Bo", "Ray", "bo@x.test")]
    book._employer_copy({"copy_question": q_copy}, {"first_name": "Dana", "last_name": "Boss", "email": "d@acme.test"},
                        {"name": "Acme"}, people)
    assert all(p.answers[77] == "Yes: Dana Boss, Acme <d@acme.test>" for p in people)
    people = [checkout.Person("Cy", "Pal", "cy@x.test")]
    book._employer_copy({"copy_question": None}, {"first_name": "Dana", "last_name": "Boss", "email": "d@x.test"},
                        None, people)                       # an individual booking (or a friend): nothing is copied
    assert not people[0].answers


def test_the_pay_period_follows_the_1st_and_15th_rule():
    from app.instructor_portal import pay_period
    p = pay_period(date(2026, 12, 9))
    assert p["paid_on"] == date(2027, 1, 1) and p["start"] == date(2026, 12, 1) and p["end"] == date(2026, 12, 15)
    p = pay_period(date(2026, 12, 20))
    assert p["paid_on"] == date(2027, 1, 15) and p["end"] == date(2026, 12, 31)
    assert pay_period(date(2027, 2, 16))["end"] == date(2027, 2, 28)
    assert "Paid Jan 15" in p["label"]


def test_confirmation_reminders_daily_from_5_days_then_two_urgent_at_3():
    from app.confirm_reminders import slot_for
    assert slot_for(6, 10) is None
    assert slot_for(5, 8) is None and slot_for(5, 9) == ("d5", False) and slot_for(4, 15) == ("d4", False)
    assert slot_for(3, 9) == ("d3am", True) and slot_for(3, 14) == ("d3pm", True)
    assert slot_for(2, 10) == ("d2", False) and slot_for(1, 10) == ("d1", True)


def test_every_cancelled_status_in_airtable_counts():
    """mt1230-27: Status options read from the NBC Master Base 12/31; Jez sets them through the Ops Hub."""
    from app.integrations import airtable
    for name in ("CANCELLED - LE", "CANCELLED - NBC", "CANCELLED - Location", "CANCELLED - No Instructor",
                 "CANCELLED - INST No Show", "CANCELLED - Time/Date Change", "CANCELLED - Weather",
                 "CANCELLED - <24hrs PAY LOCATION", "CANCELLED"):
        assert name.lower().startswith(airtable.CANCELLED_PREFIX), name
    for name in ("Send POC Cancellation", "ALT Date - BD DENIED - Cancel with POC"):
        assert not name.lower().startswith(airtable.CANCELLED_PREFIX), name


def test_the_instructor_dashboard_shows_the_renewal_code(client, sign_in):
    sign_in("priya.raman@example.test")
    page = text_of(client.get("/teach"))
    assert "Need to renew your base level?" in page and "DC-NBCVNDR" in page
    assert "Classes open for bidding" in page and "Your requests" in page and "Your assignments" in page


def test_availability_is_hours_per_day_and_has_no_locations_to_avoid(client, sign_in):
    sign_in("priya.raman@example.test")
    page = client.get("/teach/availability").get_data(as_text=True)
    assert 'name="Mon_start"' in page and 'name="Sun_end"' in page and "Locations to avoid" not in page
    assert "Send for approval" in page
