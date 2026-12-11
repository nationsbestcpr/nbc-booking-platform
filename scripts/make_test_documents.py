"""Make the test documents for the "Vendor + Associate Partner" test applicant, Renee Carter of Norfolk, VA.

The "Fill with test data" buttons on the test site use one fictional applicant per path:

* Vendor instructor: Jordan Ellis, Richmond, VA (app/demo_files/vendor/01_... to 11_..., made earlier)
* Vendor + Associate Partner: Renee Carter, Norfolk, VA (these files, RC_..., made by this script)
* Associate Partner only: Marcus Webb, Charlotte, NC (no uploads on that path)

Every file is marked as a test document of a fictional person. Run once after changing anything below:

    python3 scripts/make_test_documents.py

Needs reportlab and Pillow (development only: the app just serves the files).
"""

from __future__ import annotations

import math
import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from reportlab.lib.colors import HexColor, black, white
from reportlab.lib.pagesizes import letter, landscape
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parent.parent / "app" / "demo_files" / "vendor"
P = dict(
    first="Renee", middle="Danielle", last="Carter", short="Renee D. Carter",
    street="2207 Colley Avenue", city="Norfolk", state="VA", zip="23517",
    phone="(757) 555-0142", email="renee.carter.demo@example.com",
    dob="09/14/1985", dl_no="TEST-000-2207", dl_iss="09/14/2023", dl_exp="09/14/2031",
    business="Carter Lifesaving Academy LLC",
)
FOOT = "Test document for Nation's Best CPR application testing. Fictional person; not a valid record."
RED, NAVY, GREY = HexColor("#C8102E"), HexColor("#1F3A68"), HexColor("#666666")
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
FONT_B = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"


def foot(c: canvas.Canvas, w: float) -> None:
    c.setFont("Helvetica", 6.5)
    c.setFillColor(GREY)
    c.drawCentredString(w / 2, 22, FOOT)
    c.setFillColor(black)


def squiggle(c: canvas.Canvas, x: float, y: float, width: float, seed: int) -> None:
    rnd = random.Random(seed)
    c.setStrokeColor(HexColor("#1B2F7A"))
    c.setLineWidth(1.1)
    path = c.beginPath()
    path.moveTo(x, y)
    for i in range(1, 41):
        t = i / 40
        path.lineTo(x + width * t, y + 7 * math.sin(t * 9 + rnd.random()) * (1 - t * 0.4))
    c.drawPath(path)
    c.setStrokeColor(black)


def certificate(name: str, title: str, subtitle: str, issued: str, expires: str, cert_id: str, seed: int) -> None:
    w, h = landscape(letter)
    c = canvas.Canvas(str(OUT / name), pagesize=(w, h))
    c.setStrokeColor(RED)
    c.setLineWidth(7)
    c.rect(18, 18, w - 36, h - 36)
    c.setLineWidth(1)
    c.rect(32, 32, w - 64, h - 64)
    c.setFillColor(RED)
    c.setFont("Helvetica-Bold", 24)
    c.drawCentredString(w / 2, h - 105, "American Red Cross")
    c.setFillColor(black)
    c.setFont("Helvetica", 11)
    c.drawCentredString(w / 2, h - 125, "Certificate of Completion")
    c.setFont("Times-Italic", 12)
    c.drawCentredString(w / 2, h - 175, "This certifies that")
    c.setFont("Times-Bold", 30)
    c.drawCentredString(w / 2, h - 215, P["short"])
    c.setFont("Times-Italic", 12)
    c.drawCentredString(w / 2, h - 250, "has successfully completed the requirements for")
    c.setFillColor(RED)
    c.setFont("Helvetica-Bold", 19)
    c.drawCentredString(w / 2, h - 285, title)
    c.setFillColor(black)
    c.setFont("Helvetica", 10)
    c.drawCentredString(w / 2, h - 305, subtitle)
    c.setFillColor(GREY)
    c.setFont("Helvetica", 8.5)
    c.drawCentredString(w / 2, h - 322, "Instructor certification: authorized to teach the courses above.")
    c.setFillColor(black)
    for i, (k, v) in enumerate((("Date Issued:", issued), ("Expiration Date:", expires), ("Certificate ID:", cert_id))):
        y = 140 - i * 19
        c.setFont("Helvetica-Bold", 10)
        c.drawString(80, y, k)
        c.setFont("Helvetica", 10)
        c.drawString(190, y, v)
    squiggle(c, 470, 145, 130, seed)
    c.setStrokeColor(RED)
    c.line(450, 128, 680, 128)
    c.setFont("Helvetica", 8)
    c.drawCentredString(565, 116, "Training Program Administrator (test)")
    foot(c, w)
    c.save()


def update_record() -> None:
    w, h = letter
    c = canvas.Canvas(str(OUT / "RC_03_Step5_ARC_2025_Update_Completion.pdf"), pagesize=letter)
    c.setFillColor(RED)
    c.rect(0, h - 80, w, 80, stroke=0, fill=1)
    c.setFillColor(white)
    c.setFont("Helvetica-Bold", 20)
    c.drawString(50, h - 45, "American Red Cross")
    c.setFont("Helvetica", 10)
    c.drawString(50, h - 63, "Learning Center: Training Record")
    c.setFillColor(black)
    c.setFont("Helvetica-Bold", 15)
    c.drawString(50, h - 125, "Course Completion Record")
    rows = [("Learner:", P["short"]), ("Course:", "Instructor Update: 2025 Guidelines (r.25)"),
            ("Course type:", "Instructor update (2025 guidelines, r.25)"), ("Status:", "Completed"),
            ("Completion date:", "06/02/2025"), ("Delivery:", "Instructor-led virtual session")]
    for i, (k, v) in enumerate(rows):
        y = h - 165 - i * 24
        c.setFont("Helvetica-Bold", 10.5)
        c.drawString(60, y, k)
        c.setFont("Helvetica", 10.5)
        c.drawString(200, y, v)
    c.setFillColor(GREY)
    c.setFont("Helvetica", 9.5)
    c.drawString(60, h - 330, "This record confirms the instructor completed the 2025 guidelines update for their instructor")
    c.drawString(60, h - 344, "certification. Keep it with your instructor certificate.")
    foot(c, w)
    c.save()


def resume() -> None:
    w, h = letter
    c = canvas.Canvas(str(OUT / "RC_05_Step7_Resume.pdf"), pagesize=letter)
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 24)
    c.drawString(50, h - 70, P["short"].upper())
    c.setFillColor(black)
    c.setFont("Helvetica", 9.5)
    c.drawString(50, h - 88, f"{P['street']}, {P['city']}, {P['state']} {P['zip']}  |  {P['phone']}  |  {P['email']}")
    c.setStrokeColor(NAVY)
    c.line(50, h - 97, w - 50, h - 97)
    y = h - 122

    def head(t):
        nonlocal y
        c.setFillColor(NAVY)
        c.setFont("Helvetica-Bold", 12)
        c.drawString(50, y, t)
        c.setFillColor(black)
        y -= 16

    def line(t, bold=False, indent=0, size=9.5):
        nonlocal y
        c.setFont("Helvetica-Bold" if bold else "Helvetica", size)
        c.drawString(50 + indent, y, t)
        y -= 13.5

    head("SUMMARY")
    line("Full-time CPR, First Aid and AED instructor and Red Cross Instructor Trainer with nine years of teaching.")
    line("Run Carter Lifesaving Academy, training daycare staff, coaches, churches and hospital volunteers in Hampton Roads.")
    y -= 6
    head("INSTRUCTOR CERTIFICATIONS")
    line("American Red Cross First Aid/CPR/AED Instructor (r.25), expires June 30, 2027")
    line("American Red Cross First Aid/CPR/AED Instructor Trainer (r.25), expires June 30, 2027")
    line("2025 guidelines instructor update completed June 2, 2025")
    y -= 6
    head("TEACHING EXPERIENCE")
    line("Owner and Lead Instructor, Carter Lifesaving Academy LLC (fictional)", bold=True)
    line("2021 to present  |  Norfolk, VA", size=8.5)
    for t in ("Teach 12 to 15 First Aid/CPR/AED classes a month for childcare centers, gyms and churches.",
              "Train and mentor new Red Cross instructors as an Instructor Trainer.",
              "About 900 students certified a year; average class rating 4.8 of 5."):
        line("•  " + t, indent=10)
    y -= 4
    line("CPR Instructor, Tidewater Community Health Partners (fictional)", bold=True)
    line("2017 to 2021  |  Virginia Beach, VA", size=8.5)
    for t in ("Taught workplace First Aid/CPR/AED classes for clinic and school staff.",
              "Kept equipment and class records for a team of six instructors."):
        line("•  " + t, indent=10)
    y -= 6
    head("EQUIPMENT")
    line("4 adult manikins, 4 infant manikins, 4 AED trainers, 4 limb trainers / pool noodles, laptop with HDMI, printer.")
    y -= 6
    head("EDUCATION")
    line("B.S. Health Science, Old Dominion University (fictional entry), 2008")
    foot(c, w)
    c.save()


def background() -> None:
    w, h = letter
    c = canvas.Canvas(str(OUT / "RC_08_Step7_Background_Check_Report.pdf"), pagesize=letter)
    c.setFillColor(HexColor("#0E4D5C"))
    c.rect(0, h - 80, w, 80, stroke=0, fill=1)
    c.setFillColor(white)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(50, h - 45, "Sample Background Screening Co.")
    c.setFont("Helvetica", 9)
    c.drawString(50, h - 62, "Personal background report (ordered by the individual)")
    c.setFillColor(black)
    c.setFont("Helvetica-Bold", 14)
    c.drawString(50, h - 115, "Background Check Report")
    rows = [("Report date", "December 4, 2026"), ("Report number", "SBS-2026-221907"),
            ("Subject", f"{P['first']} {P['middle']} {P['last']}"), ("Also known as", P["short"]),
            ("Address history", f"{P['street']}, {P['city']}, {P['state']} {P['zip']} (2016 to present)"),
            ("Ordered by", f"{P['short']} (self)")]
    for i, (k, v) in enumerate(rows):
        yy = h - 140 - i * 15
        c.setFont("Helvetica-Bold", 9)
        c.drawString(58, yy, k)
        c.setFont("Helvetica", 9)
        c.drawString(180, yy, v)
    c.setFont("Helvetica-Bold", 12)
    c.drawString(50, h - 245, "Summary of searches")
    searches = ["National criminal database search",
                "National Sex Offender Registry search (all 50 states, DC, territories)",
                "County criminal search: Norfolk City, VA (7 years)",
                "County criminal search: Virginia Beach City, VA (7 years)",
                "Statewide criminal search: Virginia", "Federal criminal search"]
    for i, s in enumerate(searches):
        yy = h - 268 - i * 20
        c.setFont("Helvetica", 9)
        c.drawString(58, yy, s)
        c.setFillColor(HexColor("#1E7B34"))
        c.setFont("Helvetica-Bold", 9)
        c.drawRightString(w - 58, yy, "CLEAR")
        c.setFillColor(black)
        c.setStrokeColor(HexColor("#DDDDDD"))
        c.line(50, yy - 6, w - 50, yy - 6)
    c.setFont("Helvetica-Bold", 12)
    c.drawString(50, h - 400, "Overall result:")
    c.setFillColor(HexColor("#1E7B34"))
    c.drawString(160, h - 400, "CLEAR, no records found")
    c.setFillColor(GREY)
    c.setFont("Helvetica", 8)
    c.drawString(50, h - 422, "This report covers the searches listed above as of the report date. Searches run against fictional test data.")
    c.drawString(50, h - 434, "Sex offender registry search: national (NSOPW) and state registries.")
    foot(c, w)
    c.save()


def w9() -> None:
    w, h = letter
    c = canvas.Canvas(str(OUT / "RC_09_Step7_W-9.pdf"), pagesize=letter)
    c.setFont("Helvetica-Bold", 7)
    c.drawString(40, h - 45, "Form")
    c.setFont("Helvetica-Bold", 26)
    c.drawString(40, h - 72, "W-9")
    c.setFont("Helvetica", 5.5)
    for i, t in enumerate(("(Rev. March 2024)", "Department of the Treasury", "Internal Revenue Service")):
        c.drawString(40, h - 82 - i * 7, t)
    c.setFont("Helvetica-Bold", 12)
    c.drawCentredString(w / 2, h - 52, "Request for Taxpayer")
    c.drawCentredString(w / 2, h - 66, "Identification Number and Certification")
    c.setFont("Helvetica", 6.5)
    c.drawCentredString(w / 2, h - 80, "Go to www.irs.gov/FormW9 for instructions and the latest information.")
    c.setFont("Helvetica-Bold", 7)
    for i, t in enumerate(("Give form to the", "requester. Do not", "send to the IRS.")):
        c.drawCentredString(w - 70, h - 50 - i * 9, t)
    c.setLineWidth(0.8)
    top = h - 100
    c.rect(40, top - 190, w - 80, 190)
    boxes = [("1 Name of entity/individual. An entry is required.", P["short"], 26),
             ("2 Business name/disregarded entity name, if different from above.", P["business"], 22)]
    y = top
    for label, value, hh in boxes:
        c.setFont("Helvetica", 5.5)
        c.drawString(44, y - 7, label)
        c.setFont("Helvetica", 10)
        c.drawString(50, y - 19, value)
        y -= hh
        c.line(40, y, w - 40, y)
    c.setFont("Helvetica", 5.5)
    c.drawString(44, y - 7, "3a Check the appropriate box for federal tax classification of the entity/individual whose name is entered on line 1.")
    opts = ["Individual/sole proprietor", "C corporation", "S corporation", "Partnership", "Trust/estate", "LLC"]
    x = 50
    for i, o in enumerate(opts):
        c.rect(x, y - 22, 6, 6)
        if o == "LLC":
            c.setFont("Helvetica-Bold", 7)
            c.drawString(x + 0.8, y - 21, "X")
        c.setFont("Helvetica", 5.8)
        c.drawString(x + 9, y - 21, o + ("  Tax classification: S" if o == "LLC" else ""))
        x += 85 if o != "Individual/sole proprietor" else 105
    y -= 72
    c.line(40, y, w - 40, y)
    for label, value in (("5 Address (number, street, and apt. or suite no.)", P["street"]),
                         ("6 City, state, and ZIP code", f"{P['city']}, {P['state']} {P['zip']}"),
                         ("7 List account number(s) here (optional)", "")):
        c.setFont("Helvetica", 5.5)
        c.drawString(44, y - 7, label)
        c.setFont("Helvetica", 10)
        c.drawString(50, y - 18, value)
        y -= 23
        if y > top - 190:
            c.line(40, y, w - 40, y)
    y = top - 225
    c.setFillColor(black)
    c.rect(40, y - 3, 38, 12, stroke=0, fill=1)
    c.setFillColor(white)
    c.setFont("Helvetica-Bold", 6.5)
    c.drawString(45, y, "Part I")
    c.setFillColor(black)
    c.drawString(90, y, "Taxpayer Identification Number (TIN)")
    c.setFont("Helvetica", 6)
    c.drawString(40, y - 22, "Enter your TIN in the appropriate box. For a business, enter the employer identification")
    c.drawString(40, y - 30, "number (EIN) from the IRS.")
    c.setFont("Helvetica-Bold", 6.5)
    c.drawString(370, y - 22, "Employer identification number")
    digits = "00-0004417"
    bx = 370
    for ch in digits:
        if ch == "-":
            c.setFont("Helvetica", 10)
            c.drawString(bx + 2, y - 43, "-")
            bx += 10
            continue
        c.rect(bx, y - 48, 14, 18)
        c.setFont("Helvetica", 11)
        c.drawCentredString(bx + 7, y - 43, ch)
        bx += 16
    c.setFont("Helvetica", 5)
    c.drawString(370, y - 57, "(fictional test number)")
    y -= 90
    c.rect(40, y - 3, 40, 12, stroke=0, fill=1)
    c.setFillColor(white)
    c.setFont("Helvetica-Bold", 6.5)
    c.drawString(45, y, "Part II")
    c.setFillColor(black)
    c.drawString(90, y, "Certification")
    c.setFont("Helvetica", 5.8)
    for i, t in enumerate(("Under penalties of perjury, I certify that:",
                           "1. The number shown on this form is my correct taxpayer identification number; and",
                           "2. I am not subject to backup withholding because I have not been notified by the IRS that I am subject to backup withholding; and",
                           "3. I am a U.S. citizen or other U.S. person (defined in the instructions); and",
                           "4. The FATCA code(s) entered on this form (if any) indicating that I am exempt from FATCA reporting is correct.")):
        c.drawString(40, y - 20 - i * 8, t)
    y -= 100
    c.setFont("Helvetica-Bold", 9)
    c.drawString(40, y + 8, "Sign")
    c.drawString(40, y - 3, "Here")
    c.setFont("Helvetica", 6)
    c.drawString(75, y + 6, "Signature of U.S. person")
    squiggle(c, 160, y + 6, 110, 7)
    c.line(150, y - 4, 360, y - 4)
    c.drawString(380, y + 14, "Date")
    c.setFont("Helvetica", 10)
    c.drawString(410, y + 1, "12/03/2026")
    c.line(400, y - 4, w - 40, y - 4)
    c.setFont("Helvetica", 6)
    c.drawString(40, 55, "Cat. No. 10231X")
    c.drawRightString(w - 40, 55, "Form W-9 (Rev. 3-2024)")
    foot(c, w)
    c.save()


def insurance() -> None:
    w, h = letter
    c = canvas.Canvas(str(OUT / "RC_10_Step7_Liability_Insurance_Certificate_optional.pdf"), pagesize=letter)
    c.setFont("Helvetica-Bold", 15)
    c.drawCentredString(w / 2, h - 60, "CERTIFICATE OF LIABILITY INSURANCE")
    c.setFont("Helvetica", 8)
    c.drawCentredString(w / 2, h - 74, "Date issued: 11/20/2026")
    c.setFont("Helvetica", 7)
    c.drawString(40, h - 95, "This certificate is issued as a matter of information only and confers no rights upon the certificate holder.")
    rows = [("Insurer", "Sample Mutual Insurance Co. (fictional)"), ("Named insured", P["business"]),
            ("Address", f"{P['street']}, {P['city']}, {P['state']} {P['zip']}"),
            ("Coverage", "COMMERCIAL GENERAL LIABILITY (occurrence), including professional liability for"),
            ("", "CPR, AED and First Aid instruction"), ("Policy number", "GL-TEST-582214"),
            ("Policy effective", "11/15/2026"), ("Policy expiration", "11/15/2027"),
            ("Each occurrence", "$1,000,000"), ("General aggregate", "$2,000,000"),
            ("Certificate holder", "Nation's Best CPR")]
    c.rect(40, h - 110 - len(rows) * 16 - 20, w - 80, len(rows) * 16 + 14)
    for i, (k, v) in enumerate(rows):
        y = h - 126 - i * 16
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(50, y, k)
        c.setFont("Helvetica", 8.5)
        c.drawString(160, y, v)
    c.setFont("Helvetica", 7)
    c.drawString(40, h - 330, "Automobile liability: not included on this certificate.")
    squiggle(c, 400, h - 380, 100, 11)
    c.line(380, h - 392, w - 60, h - 392)
    c.setFont("Helvetica", 7)
    c.drawString(380, h - 402, "Authorized representative (test)")
    foot(c, w)
    c.save()


def agreement() -> None:
    w, h = letter
    c = canvas.Canvas(str(OUT / "RC_11_Step7_Professional_Responsibilities_Agreement_Signed.pdf"), pagesize=letter)
    c.setFillColor(RED)
    c.setFont("Helvetica-Bold", 8)
    c.drawString(50, h - 40, "TEST DOCUMENT - FICTIONAL DATA - NOT A REAL AGREEMENT")
    c.setFillColor(NAVY)
    c.setFont("Helvetica-Bold", 17)
    c.drawString(50, h - 72, "Nation's Best CPR")
    c.setFont("Helvetica-Bold", 13.5)
    c.drawString(50, h - 92, "Professional Responsibilities Agreement")
    c.setFillColor(GREY)
    c.setFont("Helvetica", 7.5)
    c.drawString(50, h - 104, "Vendor instructors (test stand-in until the real agreement is uploaded)")
    c.setFillColor(black)
    c.setFont("Helvetica", 9)
    items = ["As a vendor instructor with Nation's Best CPR, I agree to:",
             "1. Arrive on time, prepared, with clean and working training equipment.",
             "2. Teach each course as the certifying organization's current guidelines require.",
             "3. Treat every student with respect and keep their information private.",
             "4. Submit class records and rosters on time.", "5. Follow the Instructor Handbook.", "",
             "This page is a TEST stand-in. Replace it with NBC's real agreement on Recruiting settings."]
    for i, t in enumerate(items):
        c.drawString(50, h - 130 - i * 15, t)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(50, h - 270, "Instructor")
    c.setFont("Helvetica", 9)
    c.drawString(50, h - 287, f"Printed name:  {P['first']} {P['last']}")
    c.drawString(50, h - 310, "Signature:")
    c.setFont("Helvetica-Oblique", 16)
    c.setFillColor(NAVY)
    c.drawString(115, h - 311, f"{P['first']} {P['last']}")
    c.setFillColor(black)
    c.line(110, h - 316, 300, h - 316)
    c.setFont("Helvetica", 9)
    c.drawString(50, h - 335, "Date signed:  2026-12-09")
    c.setFillColor(RED)
    c.setFont("Helvetica-Bold", 7.5)
    c.drawString(50, 50, f"TEST DOCUMENT - {P['first']} {P['last']} is a fictional applicant used for demonstrations.")
    c.save()


# --- The driver's license, as a photo of a test card ------------------------------------------------------------

def _font(size, bold=False):
    return ImageFont.truetype(FONT_B if bold else FONT, size)


def _card(back: bool) -> Image.Image:
    W, H = 1000, 630
    card = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(card)
    d.rounded_rectangle((0, 0, W - 1, H - 1), 36, fill=(236, 240, 244, 255))
    for i in range(0, W + H, 9):                       # fine guilloche-like lines
        d.arc((-H + i - 400, -400, i + 400, H + 400), 200, 340, fill=(214, 222, 232, 255), width=1)
    if not back:
        d.rounded_rectangle((0, 0, W - 1, 110), 36, fill=(31, 58, 104, 255))
        d.rectangle((0, 70, W - 1, 110), fill=(31, 58, 104, 255))
        d.text((36, 30), "VIRGINIA", font=_font(46, True), fill="white")
        d.text((560, 22), "DRIVER'S LICENSE", font=_font(30, True), fill="white")
        d.text((560, 64), "TEST CARD · NOT A VALID ID", font=_font(17), fill=(220, 226, 240))
        d.rounded_rectangle((36, 140, 300, 480), 14, fill=(196, 206, 220, 255))
        d.ellipse((110, 190, 226, 306), fill=(140, 152, 170))
        d.pieslice((70, 300, 266, 520), 180, 360, fill=(140, 152, 170))
        red = (190, 30, 45)
        d.text((330, 150), "DL NO", font=_font(17, True), fill=red)
        d.text((410, 140), P["dl_no"], font=_font(30, True), fill=(25, 25, 35))
        d.text((330, 200), "1", font=_font(15, True), fill=red)
        d.text((352, 186), P["last"].upper(), font=_font(34, True), fill=(25, 25, 35))
        d.text((330, 246), "2", font=_font(15, True), fill=red)
        d.text((352, 232), f"{P['first']} {P['middle']}".upper(), font=_font(32, True), fill=(25, 25, 35))
        d.text((356, 290), P["street"].upper(), font=_font(22), fill=(40, 40, 50))
        d.text((356, 322), f"{P['city']}, {P['state']} {P['zip']}".upper(), font=_font(22), fill=(40, 40, 50))
        for x, k, v in ((330, "DOB", P["dob"]), (540, "EXP", P["dl_exp"]), (740, "ISS", P["dl_iss"])):
            d.text((x, 372), k, font=_font(17, True), fill=red)
            d.text((x, 396), v, font=_font(27, True), fill=(25, 25, 35))
        d.text((330, 448), "SEX F   HGT 5'-6\"   EYES HAZ   CLASS C   END NONE   RESTR NONE", font=_font(17),
               fill=(40, 40, 50))
        rnd = random.Random(3)
        pts = [(60 + i * 6, 560 + 14 * math.sin(i / 3.2) + rnd.random() * 3) for i in range(42)]
        d.line(pts, fill=(30, 40, 90), width=3)
        d.text((60, 590), P["short"], font=_font(15), fill=(60, 60, 70))
    else:
        d.text((40, 36), "VIRGINIA DRIVER'S LICENSE · BACK", font=_font(26, True), fill=(31, 58, 104))
        d.text((40, 76), "TEST CARD · NOT A VALID ID", font=_font(16), fill=(150, 40, 50))
        d.rectangle((40, 112, W - 40, 340), fill="white")
        rnd = random.Random(9)
        for row in range(12):
            x = 50
            while x < W - 60:
                bw = rnd.choice((2, 3, 5, 8))
                if rnd.random() < 0.55:
                    d.rectangle((x, 120 + row * 18, x + bw, 134 + row * 18), fill="black")
                x += bw + rnd.choice((2, 3, 4))
        for i, t in enumerate(("ENDORSEMENTS: NONE", "RESTRICTIONS: NONE", "ORGAN DONOR: YES")):
            d.text((40, 370 + i * 38), t, font=_font(20), fill=(40, 40, 50))
        d.text((40, 500), "This is a test card made for software testing. It is not a government document.",
               font=_font(15), fill=(50, 50, 60))
    stamp = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(stamp).text((250, 300), "SPECIMEN", font=_font(110, True), fill=(220, 60, 60, 55))
    card = Image.alpha_composite(card, stamp.rotate(22, center=(W / 2, H / 2)))
    return card


def license_photo(back: bool, name: str, angle: float) -> None:
    bg = Image.new("RGB", (1400, 1000), (78, 72, 66))
    grad = Image.linear_gradient("L").resize((1400, 1000)).point(lambda v: v // 5)
    bg = Image.composite(Image.new("RGB", bg.size, (96, 90, 82)), bg, grad)
    card = _card(back).resize((1010, 636)).rotate(angle, expand=True, resample=Image.BICUBIC)
    shadow = Image.new("RGBA", card.size, (0, 0, 0, 0))
    shadow.putalpha(card.getchannel("A").point(lambda a: 150 if a else 0))
    shadow = shadow.filter(ImageFilter.GaussianBlur(10))
    x, y = (1400 - card.width) // 2, (1000 - card.height) // 2
    bg.paste((20, 18, 16), (x + 14, y + 18), shadow)
    bg.paste(card, (x, y), card)
    bg.save(OUT / name, quality=90)


def main() -> None:
    certificate("RC_01_Step5_ARC_FA-CPR-AED_Instructor_Certificate.pdf", "First Aid/CPR/AED Instructor (r.25)",
                "Adult and Pediatric First Aid/CPR/AED Instructor", "06/30/2025", "06/30/2027", "TEST-ARC-4M8R2T", 3)
    certificate("RC_02_Step5_ARC_FA-CPR-AED_Instructor_Trainer_Certificate.pdf",
                "First Aid/CPR/AED Instructor Trainer (r.25)",
                "Instructor Trainer: authorized to train First Aid/CPR/AED instructors", "06/30/2025", "06/30/2027",
                "TEST-ARC-9H3W6P", 5)
    update_record()
    resume()
    license_photo(False, "RC_06_Step7_Drivers_License_Front.jpg", 2.0)
    license_photo(True, "RC_07_Step7_Drivers_License_Back.jpg", -1.5)
    background()
    w9()
    insurance()
    agreement()
    print("Made", len(list(OUT.glob("RC_*"))), "files in", OUT)


if __name__ == "__main__":
    main()
