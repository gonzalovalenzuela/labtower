# Net Monitor: botón «Actualizar OUI» junto a la tabla de equipos (solo admin), que comparte estado con el de Configuración.
# EN: Net Monitor: "Update OUI" button next to the hosts table (admin only), sharing state with the one in Settings.
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = (ROOT / "net-monitor/static/index.html").read_text(encoding="utf-8")
JS = (ROOT / "net-monitor/static/app.js").read_text(encoding="utf-8")


class OuiTableButton(unittest.TestCase):
    def test_button_in_hosts_card_header(self):
        hd = HTML[HTML.index('data-i18n="hostsTitle"'):HTML.index('id="review-bar"')]
        self.assertIn('id="btn-oui-tbl"', hd)
        self.assertRegex(hd, r'id="btn-oui-tbl"[^>]*data-on-click="updateOui"')
        self.assertRegex(hd, r'id="btn-oui-tbl"[^>]*style="display:none')

    def test_shown_only_to_admin(self):
        self.assertIn("getElementById('btn-oui-tbl');if(_bo)_bo.style.display=canAdmin()?'':'none'", JS)

    def test_both_buttons_locked_while_updating(self):
        self.assertIn("['btn-oui','ouiUpdate'],['btn-oui-tbl','ouiTblBtn']", JS)
        body = JS[JS.index("async function updateOui"):JS.index("async function saveOuiAuto")]
        self.assertIn("ouiBusy(true)", body)
        self.assertIn("ouiBusy(false)", body)

    def test_label_in_both_languages(self):
        self.assertEqual(len(re.findall(r"ouiTblBtn:'[^']+'", JS)), 2)


if __name__ == "__main__":
    unittest.main()
