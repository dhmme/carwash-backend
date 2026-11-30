"""Isolated sandbox: no bookings, invoices or payment records are created."""
from django.shortcuts import render
from django.views.decorators.http import require_GET


@require_GET
def google_pay_test(request):
    config = {
        'amount': 100, 'currency': 'SAR',
        'description': 'Code Care Google Pay sandbox - no booking',
        'publishable_api_key': 'pk_test_WVbDkj8cFBUG6CSFSMEiiefLF1gYhrcZaeApLQLG',
        'callback_url': request.build_absolute_uri(request.path),
        'supported_networks': ['visa', 'mastercard', 'mada'],
        'methods': ['googlepay'], 'language': 'ar',
        'google_pay': {
            'country': 'SA', 'label': 'Code Care', 'environment': 'TEST',
            'auth_methods': ['CRYPTOGRAM_3DS'],
        },
    }
    response = render(request, 'api/google_pay_test.html', {'config': config})
    response['Cache-Control'] = 'no-store'
    response['X-Robots-Tag'] = 'noindex, nofollow'
    return response
