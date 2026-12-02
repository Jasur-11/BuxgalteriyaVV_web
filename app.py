import hashlib
import os
import secrets
from datetime import datetime
from functools import wraps

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session as fsession,
    url_for,
)
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.security import check_password_hash, generate_password_hash

from models import (
    Base,
    Contract,
    Drug,
    Setting,
    Spek,
    SpekCounter,
    User,
    ensure_password_column,
)
from services import convert_to_pdf, render_shartnoma, render_spetsifikatsiya

COMPANIES = {
    "vivora": "VIVORA GLOBAL",
    "almas": "ALMAS PHARM MEDICINE",
}
REGIONS = {
    "uz": [
        "Toshkent shahar", "Toshkent viloyati", "Andijon", "Buxoro", "Farg‘ona",
        "Jizzax", "Xorazm", "Namangan", "Navoiy", "Qashqadaryo",
        "Qoraqalpog‘iston", "Samarqand", "Sirdaryo", "Surxondaryo",
    ],
    "ru": [
        "город Ташкент", "Ташкентская область", "Андижан", "Бухара", "Фергана",
        "Джизак", "Хорезм", "Наманган", "Навои", "Кашкадарья",
        "Каракалпакстан", "Самарканд", "Сырдарья", "Сурхандарья",
    ],
}

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", secrets.token_hex(32))
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024

_db_url = os.environ.get("DATABASE_URL", "")
if not _db_url:
    raise RuntimeError("DATABASE_URL muhit o'zgaruvchisi talab qilinadi")
if _db_url.startswith("postgresql+asyncpg://"):
    _db_url = _db_url.replace("postgresql+asyncpg://", "postgresql://", 1)

engine = create_engine(_db_url, pool_pre_ping=True, pool_recycle=180)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
ensure_password_column(engine)
Base.metadata.create_all(engine)

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")


def db() -> Session:
    if "db" not in g:
        g.db = SessionLocal()
    return g.db


@app.teardown_appcontext
def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


@app.context_processor
def inject_globals():
    return {
        "companies": COMPANIES,
        "regions": REGIONS,
        "current_user": current_user(),
        "is_admin": bool(fsession.get("is_admin")),
    }


# ---------- yordamchilar ----------

def current_user():
    uid = fsession.get("user_id")
    if not uid:
        return None
    return db().get(User, uid)


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        user = current_user()
        if user is None:
            flash("Avval tizimga kiring.", "warning")
            return redirect(url_for("login"))
        if user.status != "approved":
            return render_template("pending.html", user=user)
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not fsession.get("is_admin"):
            return redirect(url_for("admin_login"))
        return view(*args, **kwargs)
    return wrapper


def get_setting(key: str, default: str = "") -> str:
    row = db().get(Setting, key)
    return row.value if row else default


def set_setting(key: str, value: str) -> None:
    row = db().get(Setting, key)
    if row:
        row.value = value
    else:
        db().add(Setting(key=key, value=value))
    db().commit()


def next_contract_number(company: str) -> str:
    current = get_setting(f"contract_prefix_{company}", "1/26")
    try:
        if "/" in current:
            num, suffix = current.split("/", 1)
            new = f"{int(num) + 1}/{suffix}"
        else:
            new = str(int(current) + 1)
    except ValueError:
        new = current
    set_setting(f"contract_prefix_{company}", new)
    return new


def next_spek_number(company: str) -> int:
    counter = db().execute(
        select(SpekCounter).where(SpekCounter.company == company)
    ).scalar_one_or_none()
    if counter is None:
        counter = SpekCounter(company=company, last_number=0)
        db().add(counter)
        db().commit()
    counter.last_number += 1
    db().commit()
    return counter.last_number


def contract_date(company: str) -> str:
    mode = get_setting(f"contract_date_{company}", "auto")
    return datetime.now().strftime("%d.%m.%Y") if mode == "auto" else mode


def fake_telegram_id(phone: str) -> int:
    digest = hashlib.md5(phone.encode("utf-8")).hexdigest()[:14]
    return -int(digest, 16)


# ---------- asosiy sahifalar ----------

@app.route("/health")
def health():
    return jsonify(status="ok"), 200


@app.route("/manifest.json")
def manifest():
    return app.send_static_file("manifest.json")


@app.route("/sw.js")
def service_worker():
    response = app.send_static_file("sw.js")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/")
def index():
    if current_user():
        return redirect(url_for("menu"))
    return render_template("index.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        phone = (request.form.get("phone") or "").strip()
        password = request.form.get("password") or ""
        user = db().execute(select(User).where(User.phone == phone)).scalar_one_or_none()
        if not user or not user.password_hash or not check_password_hash(user.password_hash, password):
            flash("Telefon yoki parol noto‘g‘ri.", "error")
        elif user.status != "approved":
            return render_template("pending.html", user=user)
        else:
            fsession["user_id"] = user.id
            flash("Xush kelibsiz!", "success")
            return redirect(url_for("menu"))
    return render_template("login.html")


@app.route("/logout")
def logout():
    fsession.clear()
    return redirect(url_for("index"))


@app.route("/register", defaults={"step": 1}, methods=["GET", "POST"])
@app.route("/register/<int:step>", methods=["GET", "POST"])
def register(step):
    data = dict(fsession.get("reg", {}))

    if step not in (1, 2, 3, 4):
        return redirect(url_for("register", step=1))

    if request.method == "POST":
        if step == 1:
            data["company"] = request.form.get("company", "")
            data["language"] = request.form.get("language", "uz")
            if data["company"] not in COMPANIES:
                flash("Kompaniyani tanlang.", "error")
                return render_template("register.html", step=step, data=data)
        elif step == 2:
            data["first_name"] = (request.form.get("first_name") or "").strip()
            data["last_name"] = (request.form.get("last_name") or "").strip()
            if len(data["first_name"]) < 2 or len(data["last_name"]) < 2:
                flash("Ism va familiyani to‘g‘ri kiriting.", "error")
                return render_template("register.html", step=step, data=data)
        elif step == 3:
            data["phone"] = (request.form.get("phone") or "").strip()
            password = request.form.get("password") or ""
            if len(data["phone"]) < 7 or len(password) < 4:
                flash("Telefon va parolni to‘g‘ri kiriting (parol kamida 4 belgi).", "error")
                return render_template("register.html", step=step, data=data)
            existing = db().execute(
                select(User).where(User.phone == data["phone"])
            ).scalar_one_or_none()
            if existing:
                flash("Bu telefon allaqachon ro‘yxatdan o‘tgan.", "error")
                return render_template("register.html", step=step, data=data)
            data["password_hash"] = generate_password_hash(password)
        elif step == 4:
            data["region"] = request.form.get("region", "")
            if not data["region"]:
                flash("Viloyatni tanlang.", "error")
                return render_template("register.html", step=step, data=data)

            user = User(
                telegram_id=fake_telegram_id(data["phone"]),
                username=None,
                first_name=data["first_name"],
                last_name=data["last_name"],
                phone=data["phone"],
                region=data["region"],
                language=data["language"],
                company=data["company"],
                status="pending",
                password_hash=data["password_hash"],
            )
            db().add(user)
            db().commit()
            fsession.pop("reg", None)
            return render_template("pending.html", user=user)

        fsession["reg"] = data
        return redirect(url_for("register", step=step + 1))

    return render_template("register.html", step=step, data=data)


@app.route("/menu")
@login_required
def menu():
    return render_template("menu.html", user=current_user())


@app.route("/dorilar")
@login_required
def dorilar():
    return render_template("dorilar_company.html")


@app.route("/dorilar/<company>")
@login_required
def dorilar_company(company):
    if company not in COMPANIES:
        abort(404)
    drugs = db().execute(
        select(Drug).where(Drug.company == company).order_by(Drug.name)
    ).scalars().all()
    return render_template("dorilar.html", company=company, drugs=drugs)


@app.route("/shartnoma", methods=["GET", "POST"])
@login_required
def shartnoma():
    user = current_user()
    if request.method == "POST":
        company = request.form.get("company", "")
        firma = (request.form.get("firma") or "").strip()
        inn = (request.form.get("inn") or "").strip()
        if company not in COMPANIES or not firma or not inn:
            flash("Barcha maydonlarni to‘ldiring.", "error")
            return redirect(url_for("shartnoma"))

        number = next_contract_number(company)
        date = contract_date(company)
        payload = {
            "shartnoma_raqami": number,
            "sana": date,
            "firma_nomi": firma,
            "stir_raqami": inn,
        }
        try:
            docx = render_shartnoma(company, payload)
        except Exception as exc:
            flash(f"Hujjat yaratishda xato: {exc}", "error")
            return redirect(url_for("shartnoma"))
        pdf = convert_to_pdf(docx)
        file_path = pdf or docx

        contract = Contract(
            company=company, inn=inn, firma=firma, number=number, date=date,
            user_id=user.telegram_id, user_name=user.first_name + " " + user.last_name,
            pdf_data=file_path.read_bytes() if pdf else None,
            pdf_name=file_path.name if pdf else "",
        )
        db().add(contract)
        db().commit()
        return redirect(url_for("download_contract", contract_id=contract.id))

    company = request.args.get("company", user.company or "vivora")
    if company not in COMPANIES:
        company = "vivora"
    return render_template(
        "shartnoma.html",
        company=company,
        number=next_contract_number(company),
        date=contract_date(company),
    )


@app.route("/spetsifikatsiya", methods=["GET", "POST"])
@login_required
def spetsifikatsiya():
    user = current_user()
    if request.method == "POST":
        company = request.form.get("company", "")
        if company not in COMPANIES:
            flash("Kompaniyani tanlang.", "error")
            return redirect(url_for("spetsifikatsiya"))

        items = []
        for key in request.form:
            if not key.startswith("qty_"):
                continue
            try:
                drug_id = int(key[4:])
                qty = float((request.form.get(key) or "0").replace(",", "."))
            except ValueError:
                continue
            if qty <= 0:
                continue
            drug = db().get(Drug, drug_id)
            if not drug or drug.company != company:
                continue
            items.append(
                {
                    "dori_nomi": drug.name,
                    "unit": drug.unit,
                    "miqdori": qty,
                    "narxi": drug.price,
                    "umumiy_narxi": qty * drug.price,
                }
            )

        if not items:
            flash("Kamida bitta dori tanlang.", "error")
            return redirect(url_for("spetsifikatsiya"))

        total = sum(i["umumiy_narxi"] for i in items)
        number = next_spek_number(company)
        try:
            docx = render_spetsifikatsiya(
                company,
                {"spek_raqami": number, "items": items, "jami_summa": total},
            )
        except Exception as exc:
            flash(f"Hujjat yaratishda xato: {exc}", "error")
            return redirect(url_for("spetsifikatsiya"))
        pdf = convert_to_pdf(docx)
        file_path = pdf or docx

        spek = Spek(
            company=company, number=number, user_id=user.telegram_id,
            user_name=user.first_name + " " + user.last_name,
            items_json=str(items), total=total,
            pdf_data=file_path.read_bytes() if pdf else None,
            pdf_name=file_path.name if pdf else "",
        )
        db().add(spek)
        db().commit()
        return redirect(url_for("download_spek", spek_id=spek.id))

    company = request.args.get("company", user.company or "vivora")
    if company not in COMPANIES:
        company = "vivora"
    drugs = db().execute(
        select(Drug).where(Drug.company == company).order_by(Drug.name)
    ).scalars().all()
    return render_template("spetsifikatsiya.html", company=company, drugs=drugs)


@app.route("/download/contract/<int:contract_id>")
@login_required
def download_contract(contract_id):
    contract = db().get(Contract, contract_id)
    if not contract:
        abort(404)
    if contract.pdf_data:
        from io import BytesIO
        return send_file(
            BytesIO(contract.pdf_data),
            as_attachment=True,
            download_name=contract.pdf_name or f"shartnoma_{contract.number}.pdf",
        )
    return jsonify(error="PDF mavjud emas"), 404


@app.route("/download/spek/<int:spek_id>")
@login_required
def download_spek(spek_id):
    spek = db().get(Spek, spek_id)
    if not spek:
        abort(404)
    if not spek.pdf_data:
        return jsonify(error="PDF mavjud emas"), 404
    from io import BytesIO
    return send_file(
        BytesIO(spek.pdf_data),
        as_attachment=True,
        download_name=spek.pdf_name or f"spetsifikatsiya_{spek.number}.pdf",
    )


# ---------- admin panel ----------

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        if request.form.get("password") == ADMIN_PASSWORD:
            fsession["is_admin"] = True
            return redirect(url_for("admin_dashboard"))
        flash("Admin paroli noto‘g‘ri.", "error")
    return render_template("admin/login.html")


@app.route("/admin/logout")
def admin_logout():
    fsession.pop("is_admin", None)
    return redirect(url_for("index"))


@app.route("/admin")
@admin_required
def admin_dashboard():
    counts = dict(
        db().execute(select(User.status, func.count()).group_by(User.status)).all()
    )
    return render_template(
        "admin/dashboard.html",
        counts=counts,
        contracts=db().execute(select(func.count()).select_from(Contract)).scalar(),
        speks=db().execute(select(func.count()).select_from(Spek)).scalar(),
    )


@app.route("/admin/users")
@admin_required
def admin_users():
    status = request.args.get("status", "")
    stmt = select(User).order_by(User.created_at.desc())
    if status:
        stmt = stmt.where(User.status == status)
    users = db().execute(stmt).scalars().all()
    return render_template("admin/users.html", users=users, status=status)


@app.route("/admin/users/<int:user_id>/status/<status>", methods=["POST"])
@admin_required
def admin_user_status(user_id, status):
    if status not in ("approved", "rejected", "pending"):
        abort(400)
    user = db().get(User, user_id)
    if not user:
        abort(404)
    user.status = status
    db().commit()
    flash("Holat yangilandi.", "success")
    return redirect(url_for("admin_users", status=request.form.get("back", "")))


@app.route("/admin/users/<int:user_id>/company", methods=["POST"])
@admin_required
def admin_user_company(user_id):
    user = db().get(User, user_id)
    company = request.form.get("company", "")
    if user and company in COMPANIES:
        user.company = company
        db().commit()
        flash("Kompaniya o‘zgartirildi.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/password", methods=["POST"])
@admin_required
def admin_user_password(user_id):
    user = db().get(User, user_id)
    if not user:
        abort(404)
    new_password = (request.form.get("password") or "").strip() or secrets.token_urlsafe(8)
    user.password_hash = generate_password_hash(new_password)
    db().commit()
    flash(f"Yangi parol: {new_password} — foydalanuvchiga yuboring.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def admin_user_delete(user_id):
    user = db().get(User, user_id)
    if user:
        db().delete(user)
        db().commit()
        flash("Foydalanuvchi o‘chirildi.", "success")
    return redirect(url_for("admin_users"))


@app.route("/admin/drugs")
@admin_required
def admin_drugs():
    company = request.args.get("company", "vivora")
    if company not in COMPANIES:
        company = "vivora"
    drugs = db().execute(
        select(Drug).where(Drug.company == company).order_by(Drug.name)
    ).scalars().all()
    return render_template("admin/drugs.html", company=company, drugs=drugs)


@app.route("/admin/drugs/new/<company>", methods=["GET", "POST"])
@app.route("/admin/drugs/<int:drug_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_drug_form(company=None, drug_id=None):
    drug = db().get(Drug, drug_id) if drug_id else None
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        unit = (request.form.get("unit") or "упак").strip()
        try:
            price = float((request.form.get("price") or "0").replace(",", "."))
        except ValueError:
            flash("Narx noto‘g‘ri.", "error")
            return redirect(request.path)
        target_company = drug.company if drug else company
        if not name or target_company not in COMPANIES:
            flash("Nomi va kompaniyani to‘g‘ri kiriting.", "error")
            return redirect(request.path)
        if drug:
            drug.name, drug.unit, drug.price = name, unit, price
        else:
            db().add(Drug(company=target_company, name=name, unit=unit, price=price))
        db().commit()
        flash("Saqlandi.", "success")
        return redirect(url_for("admin_drugs", company=target_company))
    return render_template("admin/drug_form.html", drug=drug, company=company)


@app.route("/admin/drugs/<int:drug_id>/delete", methods=["POST"])
@admin_required
def admin_drug_delete(drug_id):
    drug = db().get(Drug, drug_id)
    company = drug.company if drug else "vivora"
    if drug:
        db().delete(drug)
        db().commit()
        flash("Dori o‘chirildi.", "success")
    return redirect(url_for("admin_drugs", company=company))


@app.route("/admin/settings", methods=["GET", "POST"])
@admin_required
def admin_settings():
    company = request.args.get("company", "vivora")
    if company not in COMPANIES:
        company = "vivora"
    if request.method == "POST":
        prefix = (request.form.get("prefix") or "").strip()
        spek = (request.form.get("spek") or "0").strip()
        date_mode = (request.form.get("date_mode") or "auto").strip()
        if prefix:
            set_setting(f"contract_prefix_{company}", prefix)
        try:
            value = int(spek)
            counter = db().execute(
                select(SpekCounter).where(SpekCounter.company == company)
            ).scalar_one_or_none()
            if counter:
                counter.last_number = value
            else:
                db().add(SpekCounter(company=company, last_number=value))
            db().commit()
        except ValueError:
            flash("Spek raqami noto‘g‘ri.", "error")
        set_setting(f"contract_date_{company}", date_mode)
        flash("Sozlamalar saqlandi.", "success")
        return redirect(url_for("admin_settings", company=company))
    return render_template(
        "admin/settings.html",
        company=company,
        prefix=get_setting(f"contract_prefix_{company}", "1/26"),
        spek_number=db().execute(
            select(SpekCounter.last_number).where(SpekCounter.company == company)
        ).scalar_one_or_none() or 0,
        date_mode=get_setting(f"contract_date_{company}", "auto"),
    )


@app.route("/admin/contracts")
@admin_required
def admin_contracts():
    inn = request.args.get("inn", "").strip()
    stmt = select(Contract).order_by(Contract.created_at.desc())
    if inn:
        stmt = stmt.where(Contract.inn == inn)
    contracts = db().execute(stmt.limit(100)).scalars().all()
    return render_template("admin/contracts.html", contracts=contracts, inn=inn)


@app.route("/admin/speks")
@admin_required
def admin_speks():
    speks = db().execute(select(Spek).order_by(Spek.created_at.desc()).limit(100)).scalars().all()
    return render_template("admin/speks.html", speks=speks)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
