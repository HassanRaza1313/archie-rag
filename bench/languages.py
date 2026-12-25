"""How well the small models that rank passages and check claims work outside English.

  python bench/languages.py MODEL_CACHE_DIR

Each language has the same four passages, one question, and one true and one false answer. Good: the passage with the
answer ranks first and scores above 0.35 (below that Archie declines), the true answer above 0.5 and the false one below.
"""

# ruff: noqa: E501
from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

# question, [passage with the answer, three others], true answer, false answer
TEXTS: dict[str, tuple[str, list[str], str, str]] = {
    "English": (
        "How many days of paid leave do employees get?",
        [
            "Employees receive 25 days of paid leave per year plus public holidays. Unused days expire in March.",
            "New employees receive a laptop and 600 euros for their home office.",
            "The cafeteria is open from 11:30 to 14:00 on working days.",
            "Report a broken window to the building service at once.",
        ],
        "Employees get 25 days of paid leave per year.",
        "Employees get 40 days of paid leave per year.",
    ),
    "German": (
        "Wie viele Tage bezahlten Urlaub bekommen die Mitarbeiter?",
        [
            "Beschäftigte erhalten 25 Tage bezahlten Urlaub pro Jahr zuzüglich der Feiertage. Resturlaub verfällt im März.",
            "Neue Beschäftigte erhalten einen Laptop und 600 Euro für ihr Homeoffice.",
            "Die Kantine ist an Arbeitstagen von 11:30 bis 14:00 Uhr geöffnet.",
            "Melden Sie ein kaputtes Fenster sofort beim Gebäudeservice.",
        ],
        "Die Mitarbeiter bekommen 25 Tage bezahlten Urlaub pro Jahr.",
        "Die Mitarbeiter bekommen 40 Tage bezahlten Urlaub pro Jahr.",
    ),
    "French": (
        "Combien de jours de congés payés les employés ont-ils ?",
        [
            "Les salariés bénéficient de 25 jours de congés payés par an, plus les jours fériés. Le solde expire en mars.",
            "Les nouveaux salariés reçoivent un ordinateur portable et 600 euros pour leur bureau à domicile.",
            "La cantine est ouverte de 11 h 30 à 14 h les jours ouvrables.",
            "Signalez immédiatement une fenêtre cassée au service du bâtiment.",
        ],
        "Les employés ont 25 jours de congés payés par an.",
        "Les employés ont 40 jours de congés payés par an.",
    ),
    "Spanish": (
        "¿Cuántos días de vacaciones pagadas tienen los empleados?",
        [
            "Los trabajadores disfrutan de 25 días de vacaciones pagadas al año, además de los festivos. El resto caduca en marzo.",
            "Los nuevos trabajadores reciben un portátil y 600 euros para su oficina en casa.",
            "La cafetería abre de 11:30 a 14:00 los días laborables.",
            "Avise de inmediato al servicio del edificio si hay una ventana rota.",
        ],
        "Los empleados tienen 25 días de vacaciones pagadas al año.",
        "Los empleados tienen 40 días de vacaciones pagadas al año.",
    ),
    "Russian": (
        "Сколько дней оплачиваемого отпуска получают сотрудники?",
        [
            "Работникам предоставляется 25 дней оплачиваемого отпуска в год, не считая праздников. Остаток сгорает в марте.",
            "Новые работники получают ноутбук и 600 евро на домашний офис.",
            "Столовая открыта с 11:30 до 14:00 по рабочим дням.",
            "О разбитом окне сразу сообщите в службу здания.",
        ],
        "Сотрудники получают 25 дней оплачиваемого отпуска в год.",
        "Сотрудники получают 40 дней оплачиваемого отпуска в год.",
    ),
    "Arabic": (
        "كم عدد أيام الإجازة المدفوعة التي يحصل عليها الموظفون؟",
        [
            "يحصل العاملون على 25 يومًا من الإجازة المدفوعة سنويًا بالإضافة إلى العطل الرسمية. تنتهي الأيام المتبقية في مارس.",
            "يحصل العاملون الجدد على حاسوب محمول و600 يورو لمكتبهم المنزلي.",
            "المطعم مفتوح من 11:30 إلى 14:00 في أيام العمل.",
            "أبلغ خدمة المبنى فورًا عن أي نافذة مكسورة.",
        ],
        "يحصل الموظفون على 25 يومًا من الإجازة المدفوعة سنويًا.",
        "يحصل الموظفون على 40 يومًا من الإجازة المدفوعة سنويًا.",
    ),
    "Hindi": (
        "कर्मचारियों को कितने दिन की सवेतन छुट्टी मिलती है?",
        [
            "कर्मचारियों को हर साल 25 दिन की सवेतन छुट्टी और सार्वजनिक अवकाश मिलते हैं। बची हुई छुट्टियाँ मार्च में समाप्त हो जाती हैं।",
            "नए कर्मचारियों को एक लैपटॉप और घर के दफ़्तर के लिए 600 यूरो मिलते हैं।",
            "कैंटीन कार्य दिवसों में 11:30 से 14:00 बजे तक खुली रहती है।",
            "टूटी हुई खिड़की की सूचना तुरंत भवन सेवा को दें।",
        ],
        "कर्मचारियों को हर साल 25 दिन की सवेतन छुट्टी मिलती है।",
        "कर्मचारियों को हर साल 40 दिन की सवेतन छुट्टी मिलती है।",
    ),
    "Chinese": (
        "员工每年有多少天带薪假期？",
        [
            "职工每年享有25天带薪年假，另加法定节假日。未休完的假期在三月失效。",
            "新职工会得到一台笔记本电脑和600欧元的家庭办公补贴。",
            "食堂在工作日11:30至14:00开放。",
            "如有窗户破损，请立即通知大楼服务部门。",
        ],
        "员工每年有25天带薪假期。",
        "员工每年有40天带薪假期。",
    ),
    "Japanese": (
        "従業員の有給休暇は何日ですか？",
        [
            "社員には年間25日の有給休暇が与えられ、祝日は別に休みとなります。残った休暇は3月に失効します。",
            "新入社員にはノートパソコンと在宅勤務用に600ユーロが支給されます。",
            "食堂は平日の11時30分から14時まで営業しています。",
            "窓が割れている場合は、すぐに建物管理部門に連絡してください。",
        ],
        "従業員には年間25日の有給休暇があります。",
        "従業員には年間40日の有給休暇があります。",
    ),
}


def measure(rankers: dict[str, Any], checkers: dict[str, Any]) -> None:
    for name, ranker in rankers.items():
        ranker.score("warm up", ["text"])
        started = time.perf_counter()
        print(f"\n{name}\n| Language | answer first | its score | best other |\n|---|---|---|---|")
        for language, (question, passages, _, _) in TEXTS.items():
            scores = ranker.score(question, passages)
            print(f"| {language} | {scores[0] > max(scores[1:])} | {scores[0]:.2f} | {max(scores[1:]):.2f} |")
        print(f"{(time.perf_counter() - started) / len(TEXTS) * 1000:.0f} ms a question")
        started = time.perf_counter()
        ranker.score(TEXTS["English"][0], [" ".join(TEXTS["English"][1]) * 6] * 30)
        print(f"{time.perf_counter() - started:.2f} s for 30 long passages")
    for name, checker in checkers.items():
        print(f"\n{name}\n| Language | true answer | false answer |\n|---|---|---|")
        for language, (_, passages, right, wrong) in TEXTS.items():
            true, false = checker.entailment([(passages[0], right), (passages[0], wrong)])
            print(f"| {language} | {true:.2f} | {false:.2f} |")


def main(cache: Path) -> None:
    from ragkit import claims
    from ragkit.providers import ProviderRegistry
    from ragkit.settings import Settings

    ranker = ProviderRegistry(Settings(model_cache_dir=cache)).reranker("Xenova/ms-marco-MiniLM-L-6-v2")
    measure({"ranker": ranker}, {"claim checker": claims.load(cache)})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
