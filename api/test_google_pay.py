from django.test import SimpleTestCase, override_settings


@override_settings(SECURE_SSL_REDIRECT=False)
class GooglePaySandboxTests(SimpleTestCase):
    def test_sandbox_uses_test_key_and_never_accesses_database(self):
        response = self.client.get('/api/payments/google-pay-test/')
        self.assertEqual(response.status_code, 200)
        config = response.context['config']
        self.assertTrue(config['publishable_api_key'].startswith('pk_test_'))
        self.assertEqual(config['methods'], ['googlepay'])
        self.assertEqual(config['google_pay']['environment'], 'TEST')
        self.assertEqual(config['google_pay']['auth_methods'], ['CRYPTOGRAM_3DS'])
        self.assertNotIn('merchant_id', config['google_pay'])
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertContains(response, 'لن يتم إنشاء حجز')

    def test_sandbox_rejects_writes(self):
        self.assertEqual(self.client.post('/api/payments/google-pay-test/').status_code, 405)
