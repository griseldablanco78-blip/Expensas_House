import copy
from io import BytesIO
from PIL import Image
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from fastapi import Request
from backend.app.core.security import require_member
from data import db
from backend.app.main import app
from backend.app.services import offers as offer_service
from backend.app.api.routes import offers as offer_routes
from backend.app.services.receipt_scanning import parse_receipt
from backend.app.services.snapshot_merge import merge_snapshot, SyncConflict


class Workflows(unittest.TestCase):
    def test_coto_bold_total_wins_over_products_subtotal(self):
        text = ('COTO CICSA\nPRODUCTO QA 45.765,01\n'
                'TOTAL PRODUCTOS 45.765,01\n'
                'DESCUENTOS POR PROMOCIONES -10.105,61\n'
                'TOTAL\n35.659,40\nVISA DEBITO')
        draft = parse_receipt(text)
        self.assertEqual(draft['printed_products_total'], 45765.01)
        self.assertEqual(draft['subtotal'], 45765.01)
        self.assertEqual(draft['total'], 35659.40)
        self.assertTrue(any('TOTAL final' in warning for warning in draft['warnings']))

    def test_coto_ocr_split_total_label_uses_final_amount_and_not_a_product(self):
        text = ('COTO CICSA\nPRODUCTO QA 45.765,01\n'
                'SUBTOT. SIN DESCUENTOS 45.765,01\n'
                'DESCUENTOS POR PROMOCIONES -10.105,61\n'
                '356594\nTor AL\n> 35.659,40\nVISA DEBITO')
        draft = parse_receipt(text)
        self.assertEqual(draft['total'], 35659.40)
        self.assertFalse(any('tor al' in item['description'].lower() for item in draft['items']))
        self.assertTrue(any('TOTAL final' in warning for warning in draft['warnings']))

    def test_retail_receipt_quantity_between_unit_price_and_line_total(self):
        text = ('Pro Trade Group\n'
                'PISTOLA BURBUJERO AUTOMATICA VARIOS COLORES\n'
                '21567 -11.100,00 x4 44.400,00\n'
                'CABLE USB AITECH CARGA RAPIDA 20W MICRO 1M\n'
                '20626 -2.300,00 x2 4.600,00\n'
                'TOTAL: $ 163.200,00')
        draft = parse_receipt(text)
        self.assertEqual(draft['total'], 163200)
        self.assertEqual(draft['items'][0]['quantity'], 4)
        self.assertEqual(draft['items'][0]['unit_price'], 11100)
        self.assertEqual(draft['items'][0]['line_total'], 44400)
        self.assertEqual(draft['items'][1]['quantity'], 2)
        self.assertEqual(draft['items'][1]['unit_price'], 2300)
        self.assertEqual(draft['items'][1]['line_total'], 4600)

    def test_vercel_production_domain_is_allowed_alongside_public_url(self):
        with patch.dict('os.environ', {
                'EXPENSA_PUBLIC_URL': 'https://expensas-house-griselda-blanco.vercel.app',
                'VERCEL_PROJECT_PRODUCTION_URL': 'expensas-house.vercel.app'}, clear=False):
            response = TestClient(app, base_url='https://expensas-house.vercel.app').get('/')
        self.assertNotEqual(response.status_code, 400)

    def test_receipt_mobile_separate_price_quantity_and_description(self):
        for block in ('2749,00\n2,00 X', '2,00 X\n2749,00'):
            with self.subTest(block=block):
                text = ('DIA ARGENTINA SA\nDescripcion (XIVA) [%BI ] IMPORTE\n'
                        + block + '\nCUNNING COLA 2,25L\n7790639003437\nSUBTOTAL 5498,00\nTOTAL 5498,00')
                draft = parse_receipt(text)
                self.assertEqual(len(draft['items']), 1)
                item = draft['items'][0]
                self.assertEqual(item['description'], 'CUNNING COLA 2,25L')
                self.assertEqual(item['quantity'], 2)
                self.assertEqual(item['unit_price'], 2749)
                self.assertEqual(item['line_total'], 5498)
                self.assertEqual(draft['store'], 'DIA')
                self.assertEqual(draft['raw_text'], text)

    def setUp(self):
        def allowed(request: Request):
            request.state.user = {"id": "test-admin", "email": "admin@example.test", "role": "admin"}
            return request.state.user
        app.dependency_overrides[require_member] = allowed
        self.addCleanup(lambda: app.dependency_overrides.pop(require_member, None))
        self.directory = tempfile.TemporaryDirectory()
        self.patches = [patch.dict('os.environ', {'EXPENSA_LIVE_OFFERS': '0'}), patch.object(db, 'DB_FILE', str(Path(self.directory.name) / 'state.json')),
                        patch.object(db, 'export_to_legacy_formats')]
        for item in self.patches:
            item.start()
        self.state = {'stock': [], 'shopping': [], 'offers': [], 'expenses': [],
                      'user_prefs': {'id': 0, 'monthlyBudget': 10000, 'totalSpent': 0}}
        db.save_db(copy.deepcopy(self.state))
        self.client = TestClient(app)

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.directory.cleanup()

    def test_parse_argentine_prices_quantities_and_printed_total(self):
        draft = parse_receipt('SUPERMERCADO\n2 x LECHE 1.500,00 3.000,00\nARROZ 1.200,00\nDESCUENTO -200,00\nTOTAL 4.000,00\nEFECTIVO 5.000,00\nVUELTO 1.000,00')
        self.assertEqual(len(draft['items']), 2)
        self.assertEqual(draft['items'][0]['quantity'], 2)
        self.assertEqual(draft['items'][0]['unit_price'], 1500)
        self.assertEqual(draft['total'], 4000)
        self.assertEqual(draft['subtotal'], 4200)
        self.assertTrue(draft['warnings'])

    def test_receipt_excludes_fiscal_data_and_keeps_vat_and_inline_discount(self):
        draft = parse_receipt('COMERCIO QA S.A.\nCUIT 30-00000000-0\nAv. Siempreviva 123\nLECHE ENTERA\n2 x 1500,00 2800,00\nTOTAL 2800,00\nIVA CONTENIDO 21,00% 485,95\nPUNTOS CLIENTE 100,00')
        self.assertEqual(len(draft['items']), 1)
        self.assertEqual(draft['items'][0]['description'], 'LECHE ENTERA')
        self.assertEqual(draft['items'][0]['discount'], 200)
        self.assertEqual(draft['vat_amount'], 485.95)
        payload = {**draft, 'id':'vat-included', 'store':'Super QA'}
        saved = self.client.post('/api/receipts/confirm', json=payload)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()['expense']['amount'], 2800)
        self.assertEqual(saved.json()['expense']['vat_amount'], 485.95)
        self.assertTrue(self.client.post('/api/receipts/confirm', json=payload).json()['duplicate'])
        self.assertEqual(db.load_db()['user_prefs']['totalSpent'], 2800)
        self.assertIn('485.95', self.client.get('/api/receipts/vat-included/text').text)

    def test_receipt_separate_vat_requires_explicit_selection(self):
        payload = {'id':'vat-separate', 'store':'Super QA', 'total':1210, 'vat_amount':210,
                   'items':[{'description':'Producto QA','quantity':1,'unit_price':1000,'line_total':1000}]}
        self.assertEqual(self.client.post('/api/receipts/confirm', json=payload).status_code, 422)
        payload['vat_included'] = False
        self.assertEqual(self.client.post('/api/receipts/confirm', json=payload).status_code, 200)
        self.assertEqual(db.load_db()['user_prefs']['totalSpent'], 1210)

    def test_receipt_multiple_vat_rates_and_product_discount(self):
        draft = parse_receipt('PAN 1000,00\nDESCUENTO PRODUCTO -100,00\nTOTAL 900,00\nIVA 21% 100,00\nIVA 10,50% 50,00')
        self.assertEqual(draft['vat_amount'], 150)
        self.assertEqual(draft['items'][0]['discount'], 100)
        self.assertEqual(draft['subtotal'], 900)

    def test_ocr_blank_lines_do_not_discard_wrapped_product_name(self):
        draft = parse_receipt('SUPERMERCADO QA\nAv. Siempreviva 123\n\nLECHE ENTERA\nLARGA VIDA QA\n\n2 x 1500,00 3000,00\n\nARROZ INTEGRAL QA 1200,00\nTOTAL 4200,00')
        self.assertEqual(len(draft['items']), 2)
        self.assertEqual(draft['items'][0]['description'], 'LECHE ENTERA LARGA VIDA QA')
        self.assertEqual(draft['items'][0]['quantity'], 2)
        self.assertEqual(draft['subtotal'], 4200)

    def test_decimal_bottle_size_stays_in_product_description(self):
        for name in ('Cunning Cola 2.25L', 'Cunning Cola 2,25 L', 'Harina 0,50 kg'):
            with self.subTest(name=name):
                draft = parse_receipt(name + ' 1500,00\nTOTAL 1500,00')
                self.assertEqual(draft['items'][0]['description'], name)
                self.assertEqual(draft['items'][0]['unit_price'], 1500)
                self.assertEqual(draft['items'][0]['discount'], 0)

    def test_price_fragment_is_not_a_product_name(self):
        draft = parse_receipt('a ,00) 1500,00\nTOTAL 1500,00')
        self.assertEqual(draft['items'], [])
        self.assertTrue(draft['warnings'])

    def test_receipt_header_proposes_store_and_purchase_date(self):
        draft = parse_receipt('DIA ARGENTINA SA\nCUIT 30-00000000-0\nNUM. 12813-00000000 15-11-2026 20:18:42\nLECHE 1500,00\nTOTAL 1500,00\nCAE 000 F.vto: 2026-11-25')
        self.assertEqual(draft['store'], 'DIA')
        self.assertEqual(draft['purchase_date'], '2026-11-15')

    def test_zero_discount_summary_does_not_invent_discount_from_ocr_unit_price(self):
        draft = parse_receipt('DIA ARGENTINA SA\nCant./Precio Unit.\nDescripcion (XIVA) IMPORTE\n2,00 X 27149,00\nCUNNING COLA 2,251 (21,00) 5498 ,00\nDESCUENTOS: 0,00\nTOTAL $5498.00')
        self.assertEqual(draft['items'][0]['description'], 'CUNNING COLA 2,251')
        self.assertEqual(draft['items'][0]['unit_price'],2749)
        self.assertEqual(draft['items'][0]['discount'],0)
        self.assertTrue(any('precio unitario' in w for w in draft['warnings']))
        self.assertTrue(any('presentación' in w for w in draft['warnings']))

    def test_quantity_price_above_product_and_parenthesized_vat_rate(self):
        draft = parse_receipt('DIA ARGENTINA SA\nCUIT:30-00000000-0\nAV A.T. ALVEAR 822\nDON TORCUATO\nIVA RESPONSABLE INSCRIPTO\nCant./Precio Unit.\nDescripcion (%IVA) [%BI] IMPORTE\n2,00 X 2749,00\nCUNNING COLA 2,25L (21,00) 5498,00\n7790000000000\nSUBTOTAL 5498,00\nDESCUENTOS 0,00\nTOTAL $5498.00\nIVA CONTENIDO 954,20\nOTROS TRIBUTOS NACIONALES INDIRECTOS 395,31\nEFECTIVO $6000,00\nSU VUELTO $502,00')
        self.assertEqual(len(draft['items']), 1)
        item = draft['items'][0]
        self.assertEqual(item['description'], 'CUNNING COLA 2,25L')
        self.assertEqual(item['quantity'], 2)
        self.assertEqual(item['unit_price'], 2749)
        self.assertEqual(item['line_total'], 5498)
        self.assertEqual(item['discount'], 0)
        self.assertEqual(draft['vat_amount'], 954.20)
        self.assertEqual(draft['total'], 5498)
        response = self.client.post('/api/receipts/confirm', json={**draft,'id':'cola-layout','store':'DIA QA'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(db.load_db()['user_prefs']['totalSpent'],5498)

    def test_wrapped_receipt_description_survives_confirmation(self):
        draft = parse_receipt('SUPERMERCADO\nLECHE ENTERA\nLARGA VIDA 1 LITRO\n1.500,00\nTOTAL 1.500,00')
        self.assertEqual(draft['items'][0]['description'], 'LECHE ENTERA LARGA VIDA 1 LITRO')
        ticket = {'id': 'wrapped', 'store': 'Super', 'items': draft['items'], 'total': draft['total']}
        self.assertEqual(self.client.post('/api/receipts/confirm', json=ticket).status_code, 200)
        saved = self.client.get('/api/expenses').json()[0]
        self.assertEqual(saved['items'], draft['items'])

    @patch.object(offer_service, 'ratoneando_offers', return_value=([], 'Sin proveedor'))
    def test_web_created_offer_is_searchable_on_web_and_android(self, _):
        created = self.client.post('/api/offers/saved', json={
            'product': 'Leche entera 1 litro', 'store': 'Super local', 'price': 1500})
        self.assertEqual(created.status_code, 200)
        web = self.client.get('/api/offers/compare', params={'q': 'leche entera 1 litro'}).json()
        android = self.client.get('/offers', params={'q': 'leche entera 1 litro'}).json()
        self.assertEqual(web['top_offer']['promo_price'], 1500)
        self.assertEqual(web['top_offer']['product'], android[0]['name'])
        self.assertEqual(web['top_offer']['store'], android[0]['store'])

    def test_wrapped_product_with_quantity_and_fiscal_suffix(self):
        draft = parse_receipt('LECHE ENTERA\n2 x 1.500,00 3.000,00 A\nTOTAL 3.000,00')
        self.assertEqual(draft['items'][0]['description'], 'LECHE ENTERA')
        self.assertEqual(draft['items'][0]['quantity'], 2)
        self.assertEqual(draft['items'][0]['line_total'], 3000)

    def test_monthly_budget_rejects_negative_and_receipt_rejects_invalid_date(self):
        self.assertEqual(self.client.post('/api/budget', json={'monthlyBudget': -1}).status_code, 422)
        ticket = {'id': 'date', 'store': 'Super A', 'total': 100,
                  'items': [{'description': 'Arroz', 'quantity': 1, 'unit_price': 100, 'line_total': 100}],
                  'purchase_date': '2026-02-31'}
        self.assertEqual(self.client.post('/api/receipts/confirm', json=ticket).status_code, 422)
        self.assertEqual(self.client.get('/api/expenses').json(), [])

    def test_monthly_report_uses_purchase_date_and_argentine_midnight(self):
        from datetime import datetime, timezone
        self.state['expenses'] = [
            {'id': 'oct', 'amount': 1200, 'store': 'Super A', 'purchase_date': '2026-10-10'},
            {'id': 'nov', 'amount': 500, 'store': 'Super B', 'purchase_date': '2026-11-01'},
            {'id': 'boundary', 'amount': 300, 'note': 'Super A',
             'timestamp': int(datetime(2026, 11, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)}]
        db.save_db(self.state)
        october = self.client.get('/api/budget?month=2026-10').json()
        self.assertEqual(october['totalSpent'], 1500)
        self.assertEqual(october['remaining'], 8500)
        self.assertEqual(october['by_store'], [{'store': 'Super A', 'amount': 1500}])
        self.assertEqual(self.client.get('/api/budget?month=2026-11').json()['totalSpent'], 500)
        self.assertEqual(self.client.get('/api/budget?month=2026-13').status_code, 422)

    def test_receipt_archive_text_date_and_duplicate_do_not_double_spend(self):
        from backend.app.services import receipt_archive
        content = BytesIO()
        Image.new('RGB', (200, 400), 'white').save(content, format='PNG')
        with patch.object(receipt_archive, 'ARCHIVE_DIR', Path(self.directory.name) / 'receipts'), patch(
                'backend.app.api.routes.receipts.scan_receipt', return_value=parse_receipt('LECHE 1500,00\nTOTAL 1500,00')):
            draft = self.client.post('/api/receipts/scan', files={'image': ('ticket.png', content.getvalue(), 'image/png')}).json()
            self.assertTrue(receipt_archive.image_path(draft['receipt_image']).is_file())
            # An unconfirmed upload is never directly available as a registered expense.
            self.assertEqual(self.client.get('/api/receipts/' + draft['receipt_image'] + '/image').status_code, 404)
            ticket = {key: draft[key] for key in ('items', 'total', 'raw_text', 'receipt_image')}
            ticket.update(id='archived', store='Super A', purchase_date='2026-10-12')
            response = self.client.post('/api/receipts/confirm', json=ticket)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(self.client.post('/api/receipts/confirm', json=ticket).json()['duplicate'])
            text = self.client.get('/api/receipts/archived/text')
            self.assertEqual(text.status_code, 200)
            self.assertIn('Super A', text.text)
            self.assertIn('2026-10-12', text.text)
            self.assertIn('LECHE 1500,00', text.text)
            image = self.client.get('/api/receipts/archived/image')
            self.assertEqual(image.status_code, 200)
            self.assertEqual(Image.open(BytesIO(image.content)).size, (200, 400))
            self.assertEqual(self.client.get('/api/budget?month=2026-10').json()['totalSpent'], 1500)

    def test_decimal_quantity_is_not_parsed_as_price(self):
        draft = parse_receipt('LECHE ENTERA\n2,00 x 1.500,00 3.000,00 A\nTOTAL 3.000,00')
        self.assertEqual(draft['items'][0]['description'], 'LECHE ENTERA')
        self.assertEqual(draft['items'][0]['quantity'], 2)
        self.assertEqual(draft['items'][0]['unit_price'], 1500)

    def test_product_discount_and_detail_are_saved_and_deduct_net_amount(self):
        ticket = {'id':'discounted', 'store':'Super QA', 'purchase_date':'2026-11-12', 'total':2800,
                  'items':[{'description':'Leche', 'detail':'Entera 1 litro', 'quantity':2,
                            'unit_price':1500, 'discount':200, 'line_total':2800}]}
        response = self.client.post('/api/receipts/confirm', json=ticket)
        self.assertEqual(response.status_code, 200, response.text)
        saved = response.json()['expense']
        self.assertEqual(saved['items'][0]['discount'], 200)
        self.assertEqual(saved['items'][0]['detail'], 'Entera 1 litro')
        self.assertEqual(self.client.get('/api/budget?month=2026-11').json()['totalSpent'], 2800)
        self.assertIn('descuento 200', self.client.get('/api/receipts/discounted/text').text)
        ticket['id'] = 'invalid-discount'; ticket['items'][0]['discount'] = 500
        self.assertEqual(self.client.post('/api/receipts/confirm', json=ticket).status_code, 422)

    def test_confirm_receipt_updates_budget_once_and_preserves_details(self):
        ticket = {'id': 'receipt-1', 'store': 'Supermercado', 'total': 3000,
                  'items': [{'description': 'Leche', 'quantity': 2, 'unit_price': 1500, 'line_total': 3000}]}
        self.assertEqual(self.client.post('/api/receipts/confirm', json=ticket).status_code, 200)
        repeated = self.client.post('/api/receipts/confirm', json=ticket)
        self.assertTrue(repeated.json()['duplicate'])
        self.assertEqual(self.client.get('/api/budget').json()['totalSpent'], 3000)
        self.assertEqual(len(self.client.get('/api/expenses').json()), 1)
        self.assertEqual(self.client.get('/api/expenses').json()[0]['items'][0]['quantity'], 2)

    def test_reject_mismatched_unit_price_and_unexplained_total(self):
        ticket = {'id': 'bad', 'store': 'Super', 'total': 500,
                  'items': [{'description': 'Leche', 'quantity': 2, 'unit_price': 1500, 'line_total': 3000}]}
        self.assertEqual(self.client.post('/api/receipts/confirm', json=ticket).status_code, 422)
        ticket['adjustment_note'] = 'Descuento'
        self.assertEqual(self.client.post('/api/receipts/confirm', json=ticket).status_code, 200)
        ticket['id'] = 'other'
        ticket['items'][0]['line_total'] = 2000
        self.assertEqual(self.client.post('/api/receipts/confirm', json=ticket).status_code, 422)

    def test_menu_buttons_and_numbers_share_actions(self):
        for message, action in [('1', 'comparator'), ('opción 2', 'budget'), ('3', 'stock')]:
            response = self.client.post('/api/ai/chat', json={'message': message})
            self.assertEqual(response.json()['action'], action)

    @patch.object(offer_service, 'ratoneando_offers', return_value=([], ''))
    def test_milk_search_requires_product_brand_size_and_single_pack(self, _):
        self.state['offers'] = [
            {'id':'milk','product':'Leche La Serenísima entera 1L','store':'A','price':1500},
            {'id':'brand-first','product':'LaSerenisima Leche descremada 1000 ml','store':'B','price':1600},
            {'id':'carton','product':'Leche en caja La Serenísima 1L','store':'B','price':1700},
            {'id':'cookie','product':'Galletitas con leche La Serenísima 1L','store':'C','price':100},
            {'id':'rice','product':'Arroz con leche La Serenísima 1L','store':'C','price':100},
            {'id':'bar','product':'Barrita con leche La Serenísima 1L','store':'C','price':100},
            {'id':'condensed','product':'Leche condensada La Serenísima 1L','store':'C','price':100},
            {'id':'wrong-brand','product':'Leche otra marca 1L','store':'C','price':100},
            {'id':'wrong-size','product':'Leche La Serenísima 1,5L','store':'C','price':100},
            {'id':'pack','product':'Leche La Serenísima pack 6x1L','store':'C','price':100}]
        db.save_db(self.state)
        for query in ('leche La Serenísima de 1L', 'Quiero encontrar leche marca LaSerenisima de un litro', 'La Serenísima leche 1000ml', 'leche LaSerenisima1L'):
            with self.subTest(query=query):
                result=offer_service.compare_supermarket_offers(query,'price')
                self.assertEqual({o['id'] for o in result['offers']},{'milk','brand-first','carton'})
                self.assertEqual(result['top_offer']['id'],'milk')
        missing=offer_service.compare_supermarket_offers('leche inexistente 1L')
        self.assertEqual(missing['offers'],[])
        self.assertIsNone(missing['top_offer'])

    @patch.object(offer_service, 'ratoneando_offers', return_value=([], 'Sin proveedor'))
    def test_voice_phrases_filter_exact_product_and_sort_by_discount_or_price(self, _):
        self.state['offers'] = [
            {'id': '1', 'product': 'Leche entera', 'store': 'A', 'price': '$1.200', 'saving': '10% off'},
            {'id': '2', 'product': 'Leche entera', 'store': 'B', 'price': '$1.500', 'saving': '25% off'},
            {'id': '3', 'product': 'Arroz', 'store': 'C', 'price': '$800', 'saving': '50% off'}]
        db.save_db(self.state)
        result = offer_service.compare_supermarket_offers('Quiero saber la oferta top de leche entera')
        self.assertEqual(result['top_offer']['store'], 'A')
        by_discount = offer_service.compare_supermarket_offers('leche entera', 'discount')
        self.assertEqual(by_discount['offers'][0]['store'], 'B')
        self.assertEqual(by_discount['top_offer']['store'], 'A')
        self.assertEqual(len(result['offers']), 2)
        self.assertEqual(offer_service.compare_supermarket_offers('leche entera', 'price')['top_offer']['store'], 'A')
        self.assertEqual(offer_service.compare_supermarket_offers('producto inexistente')['offers'], [])
        chat = self.client.post('/api/ai/chat', json={'message': 'leche entera', 'context': 'offers'}).json()
        self.assertEqual(chat['comparison']['top_offer']['store'], 'A')

    @patch.object(offer_service, 'ratoneando_offers', return_value=([], 'Sin proveedor'))
    def test_equivalent_sizes_and_unknown_presentation(self, _):
        self.state['offers'] = [
            {'id': 'unknown', 'product': 'Leche entera', 'store': 'A', 'price': 800},
            {'id': 'litre', 'product': 'Leche entera 1L', 'store': 'B', 'price': 1500},
            {'id': 'large', 'product': 'Leche entera 1,5 litros', 'store': 'C', 'price': 1300},
            {'id': 'skim', 'product': 'Leche descremada 1000 ml', 'store': 'D', 'price': 900}]
        db.save_db(self.state)
        for query in ('leche entera de 1 lt', 'leche entera un litro', 'leche entera 1000ml'):
            result = offer_service.compare_supermarket_offers(query, 'price')
            self.assertEqual([o['id'] for o in result['offers']], ['litre'])
            self.assertEqual(result['top_offer']['id'], 'litre')
            self.assertTrue(result['offers'][0]['size_confirmed'])
        self.assertEqual(offer_service.clean_query('Aceite 1,5 L'), offer_service.clean_query('Aceite 1500 cc'))
        self.assertEqual(offer_service.clean_query('Arroz 1 kg'), offer_service.clean_query('Arroz 1000 gramos'))
        self.state['offers'] = self.state['offers'][:1]
        db.save_db(self.state)
        result = offer_service.compare_supermarket_offers('leche entera de 1 lt')
        self.assertEqual(result['offers'], [])
        self.assertIsNone(result['top_offer'])
        self.state['offers'][0]['product'] = 'Leche entera 1 litro'
        self.state['offers'][0]['price'] = ''
        db.save_db(self.state)
        result = offer_service.compare_supermarket_offers('leche entera de 1 lt')
        self.assertEqual(result['offers'], [])
        self.assertIn('precio válido', result['warning'])
        self.assertIn('falta un precio válido', result['ai_analysis']['verdict'])

    @patch.object(offer_service, 'ratoneando_offers', return_value=([], 'Sin proveedor'))
    def test_explicit_kilogram_excludes_half_kilo_unknown_and_conflicting_sizes(self, _):
        self.state['offers'] = [
            {'id':str(index), 'product':name, 'store':'QA', 'price':1000+index}
            for index,name in enumerate(('Arroz QA 1 kg', 'Arroz QA 1000 gramos', 'Arroz QA 1.000 g',
                'Arroz QA 500 g', 'Arroz QA 0,5 kg', 'Arroz QA 2 kg', 'Arroz QA', 'Arroz QA 1 kg / 500 g'))]
        db.save_db(self.state)
        all_sizes=offer_service.compare_supermarket_offers('Arroz QA')
        self.assertEqual(len(all_sizes['offers']),8)
        for query in ('Arroz QA 1 kg', 'Arroz QA 1000g', 'Arroz QA 1.000 gr'):
            with self.subTest(query=query):
                result=offer_service.compare_supermarket_offers(query)
                self.assertEqual([offer['id'] for offer in result['offers']], ['0','1','2'])
                self.assertEqual(result['top_offer']['id'],'0')

    def test_coto_weight_abbreviations_keep_exact_size(self):
        self.assertEqual(offer_service.clean_query('Arroz Blanco 1 Kgm'), offer_service.clean_query('Arroz Blanco 1000 g'))
        self.assertEqual(offer_service.clean_query('Arroz Blanco 500 Grm'), offer_service.clean_query('Arroz Blanco 0,5 kg'))

    def test_delete_receipt_reverses_budget_once_and_stale_sync_cannot_restore_it(self):
        payload={'id':'remove-me','store':'Día QA','items':[{'description':'Arroz','quantity':1,'unit_price':1500,'line_total':1500}], 'total':1500,'purchase_date':'2026-11-15'}
        self.assertEqual(self.client.post('/api/receipts/confirm',json=payload).status_code,200)
        baseline=copy.deepcopy(db.load_db())
        self.assertEqual(self.client.delete('/api/receipts/remove-me').status_code,200)
        self.assertEqual(db.load_db()['user_prefs']['totalSpent'],0)
        self.assertEqual(self.client.delete('/api/receipts/remove-me').status_code,200)
        self.assertEqual(db.load_db()['user_prefs']['totalSpent'],0)
        self.assertEqual(self.client.get('/api/receipts/remove-me/image').status_code,404)
        self.assertEqual(self.client.get('/api/receipts/remove-me/text').status_code,404)
        self.assertEqual(self.client.post('/api/receipts/confirm',json=payload).status_code,422)
        for old_baseline in (None,baseline):
            merged=merge_snapshot(db.load_db(),baseline,old_baseline)
            self.assertEqual(merged['expenses'],[])
            self.assertEqual(merged['user_prefs']['totalSpent'],0)
        self.assertEqual(self.client.delete('/api/receipts/unknown').status_code,404)

    @patch.object(offer_service, 'ratoneando_offers', return_value=([], ''))
    def test_white_rice_compares_all_brands_unless_explicitly_requested(self, _):
        self.state['offers']=[{'id':str(index),'product':name,'brand':brand,'store':'Día','price':price}
            for index,(name,brand,price) in enumerate([
                ('Arroz Blanco Doble Calidad Dia 1 Kg','DIA',3050),
                ('Arroz Largo Fino Luchetti 1 Kg','LUCCHETTI',1456),
                ('Molinos Ala Arroz Largo Fino 1 Kg','MOLINOS ALA',2240),
                ('Arroz Integral Cuquets 1 Kg','CUQUETS',1450),
                ('Arroz Parboil Luchetti 1 Kg','LUCCHETTI',1709),
                ('Arroz Largo Fino Luchetti 500 g','LUCCHETTI',800),
                ('Arroz con leche Dia 1 Kg','DIA',700),
                ('Galletitas de arroz Dia 1 Kg','DIA',600),
                ('Arroz Amarillo Luchetti 1 Kg','LUCCHETTI',500),
                ('Arroz Con Azafran Dia 1 Kg','DIA',400),
                ('Arroz Doble Carolina Luchetti 1 Kg','LUCCHETTI',1600),
                ('Arroz Partido Molinos Ala 1 Kg','MOLINOS ALA',1700)])]
        db.save_db(self.state)
        all_brands=offer_service.compare_supermarket_offers('Arroz blanco 1 kg')
        self.assertEqual([row['id'] for row in all_brands['offers']],['1','10','11','2','0'])
        for kind,expected in [('fino',['1','2']),('doble',['10','0']),('partido',['11'])]:
            filtered=offer_service.compare_supermarket_offers('Arroz blanco '+kind+' 1 kg')
            self.assertEqual([row['id'] for row in filtered['offers']],expected)
        self.assertEqual(all_brands['top_offer']['brand'],'LUCCHETTI')
        dia=offer_service.compare_supermarket_offers('Arroz blanco Dia 1 kg')
        self.assertEqual([row['id'] for row in dia['offers']],['0'])
        without_size=offer_service.compare_supermarket_offers('Arroz blanco')
        self.assertIn('5',[row['id'] for row in without_size['offers']])

    @patch.object(offer_service, 'ratoneando_offers', return_value=([], ''))
    def test_loyalty_notice_does_not_change_observed_prices_or_ranking(self, _):
        stores=['Día','Coto','Carrefour','Vea','Jumbo']
        self.state['offers']=[{'id':store,'product':'Arroz 1kg','store':store,'price':1500+index} for index,store in enumerate(stores)]
        db.save_db(self.state)
        result=offer_service.compare_supermarket_offers('arroz 1 kg')
        self.assertEqual([row['promo_price'] for row in result['offers']],[1500,1501,1502,1503,1504])
        self.assertEqual([row['loyalty_program'] for row in result['offers']],['Club Día','Comunidad Coto','Mi Carrefour','Vea Ahorro','Jumbo Más'])
        for row in result['offers']:
            self.assertIn('No se calculan beneficios personales',row['loyalty_notice'])
            self.assertTrue(row['loyalty_url'].startswith('https://'))
        self.assertEqual(result['top_offer']['store'],'Día')

    def test_saved_offer_photo_is_validated_and_used_in_comparison(self):
        self.state['offers'] = [{'id':'saved', 'product':'Leche entera', 'store':'A', 'price':''}]
        db.save_db(self.state)
        updated = self.client.patch('/api/offers/saved/saved', json={'product':'Leche entera 1 litro', 'price':1200})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(self.client.patch('/api/offers/saved/saved', json={'product':'Leche', 'price':-1}).status_code, 422)
        self.assertEqual(self.client.post('/api/offers/saved/saved/image', files={'image':('bad.png', b'not an image', 'image/png')}).status_code, 422)
        with patch.object(offer_routes, 'IMAGE_DIR', Path(self.directory.name) / 'images'):
            photo = BytesIO(); Image.new('RGB',(10,10),'green').save(photo, format='PNG')
            uploaded = self.client.post('/api/offers/saved/saved/image', files={'image':('photo.png', photo.getvalue(), 'image/png')})
            self.assertEqual(uploaded.status_code, 200, uploaded.text)
            url = uploaded.json()['image_url']
            fetched = self.client.get(url)
            self.assertEqual(fetched.status_code, 200)
            self.assertEqual(fetched.headers['content-type'], 'image/jpeg')
            with patch.object(offer_service, 'ratoneando_offers', return_value=([], '')):
                result = offer_service.compare_supermarket_offers('leche entera 1lt')
            self.assertEqual(result['top_offer']['image_url'], url)

    def test_sync_retains_new_web_ticket_when_phone_changes_stock(self):
        baseline = copy.deepcopy(self.state)
        remote = copy.deepcopy(baseline)
        remote['expenses'] = [{'id': 'web-ticket', 'amount': 3000, 'items': [{'description': 'Leche'}]}]
        remote['user_prefs']['totalSpent'] = 3000
        local = copy.deepcopy(baseline)
        local['stock'] = [{'id': 'phone', 'name': 'Arroz'}]
        db.save_db(remote)
        response = self.client.post('/api/sync', json={**local, 'baseline': baseline})
        self.assertEqual(response.status_code, 200)
        merged = response.json()['data']
        self.assertEqual(merged['expenses'], remote['expenses'])
        self.assertEqual(merged['stock'], local['stock'])
        self.assertEqual(merged['user_prefs']['totalSpent'], 3000)

    def test_sync_conflict_does_not_write(self):
        baseline = copy.deepcopy(self.state)
        baseline['stock'] = [{'id': 'x', 'stockQuantity': 2}]
        remote, local = copy.deepcopy(baseline), copy.deepcopy(baseline)
        remote['stock'][0]['stockQuantity'] = 1
        local['stock'][0]['stockQuantity'] = 0
        db.save_db(remote)
        response = self.client.post('/api/sync', json={**local, 'baseline': baseline})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(db.load_db()['stock'][0]['stockQuantity'], 1)

    def test_first_pairing_preserves_remote_and_imports_local_expenses_once(self):
        local = copy.deepcopy(self.state)
        local['expenses'] = [{'id': 'phone', 'amount': 1500}]
        first = merge_snapshot(self.state, local)
        second = merge_snapshot(first, local)
        self.assertEqual(second['user_prefs']['totalSpent'], 1500)

    def test_corrupt_database_is_never_reset(self):
        Path(db.DB_FILE).write_text('{broken', encoding='utf-8')
        with self.assertRaises(RuntimeError):
            db.load_db()
        self.assertEqual(Path(db.DB_FILE).read_text(encoding='utf-8'), '{broken')

    def test_price_formats_and_nonfinite_values(self):
        for value in ('$1.500,25', '$1,500.25', 1500.25):
            self.assertEqual(offer_service.money(value), 1500.25)
        self.assertEqual(offer_service.money('$1.500'), 1500)
        self.assertIsNone(offer_service.money(float('nan')))

    @patch.object(offer_service, 'ratoneando_offers', return_value=([], ''))
    def test_second_unit_discount_is_not_single_unit_discount(self, _):
        self.state['offers'] = [{'id': 'bulk', 'product': 'Leche', 'store': 'A',
                                 'price': 1500, 'saving': '2do al 70%'}]
        db.save_db(self.state)
        offer = offer_service.compare_supermarket_offers('leche')['top_offer']
        self.assertEqual(offer['saving_percent'], 35)
        self.assertEqual(offer['promo_price'], 1500)
        self.assertTrue(offer['conditions'])


if __name__ == '__main__':
    unittest.main()
