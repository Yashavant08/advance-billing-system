import base64
from decimal import Decimal, InvalidOperation
from io import BytesIO
import random

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
import qrcode

from .models import Customer, DistributorProfile, Invoice, InvoiceItem, Product

import re
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db.models import Q
from django.shortcuts import redirect, render

from .models import DistributorProfile

User = get_user_model()


def _normalize_phone(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def register_view(request):
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        email = request.POST.get("email", "").strip().lower()
        raw_phone = request.POST.get("phone", "").strip()
        password = request.POST.get("password", "")
        confirm_password = request.POST.get("confirm_password", "")

        if not name or not email or not raw_phone:
            messages.error(request, "Please fill in all required fields.")
            return redirect("register")

        digits = _normalize_phone(raw_phone)
        if len(digits) < 10:
            messages.error(request, "Please enter a valid 10-digit mobile number.")
            return redirect("register")

        clean_phone = digits[-10:]

        if len(password) < 6:
            messages.error(request, "Password must be at least 6 characters long.")
            return redirect("register")

        if confirm_password and password != confirm_password:
            messages.error(request, "Password and Confirm Password do not match.")
            return redirect("register")

        if User.objects.filter(Q(username__iexact=email) | Q(email__iexact=email)).exists():
            messages.error(request, "This email address is already registered.")
            return redirect("register")

        if DistributorProfile.objects.filter(phone__endswith=clean_phone).exists():
            messages.error(request, "This mobile number is already linked to another account.")
            return redirect("register")

        user = User.objects.create_user(
            username=email,
            email=email,
            password=password,
            first_name=name,
        )
        DistributorProfile.objects.create(user=user, phone=clean_phone)

        messages.success(request, "Registration successful! You can now sign in with your email or mobile number.")
        return redirect("login")

    return render(request, "billing_app/register.html")

def login_view(request):
    if request.method == "POST":
        identifier = request.POST.get("email", "").strip()
        password = request.POST.get("password", "")

        matched_user = _find_user_by_email_or_mobile(identifier)
        auth_username = matched_user.username if matched_user else identifier

        user = authenticate(request, username=auth_username, password=password)

        if user is not None:
            login(request, user)
            messages.success(request, "Login successful!")
            return redirect("dashboard")

        messages.error(request, "Invalid email/mobile number or password.")
        return redirect("login")

    return render(request, "billing_app/login.html")

def logout_view(request):
    logout(request)
    return redirect('login')


@login_required(login_url='login')
def dashboard_view(request):
    return render(request, 'billing_app/dashboard.html')


@login_required(login_url='login')
def profile_view(request):
    profile, _ = DistributorProfile.objects.get_or_create(user=request.user)

    form_data = {
        'name': request.user.first_name,
        'email': request.user.email,
        'phone': profile.phone or '',
    }

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()

        form_data = {
            'name': name,
            'email': email,
            'phone': phone,
        }

        errors = []

        if not name:
            errors.append("Name is required.")

        if not email:
            errors.append("Email is required.")
        else:
            try:
                validate_email(email)
            except ValidationError:
                errors.append("Please enter a valid email address.")

        if email and User.objects.filter(username=email).exclude(pk=request.user.pk).exists():
            errors.append("This email is already registered with another account.")

        clean_phone = ''.join(ch for ch in phone if ch.isdigit() or ch == '+')
        digits_only = ''.join(ch for ch in clean_phone if ch.isdigit())
        if len(digits_only) < 10 or len(digits_only) > 15:
            errors.append("Please enter a valid phone number (10 to 15 digits).")

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            request.user.first_name = name
            request.user.email = email
            request.user.username = email
            request.user.save()

            profile.phone = clean_phone
            profile.save()

            messages.success(request, "Profile updated successfully!")
            return redirect('profile')

    return render(
        request,
        'billing_app/profile.html',
        {
            'profile': profile,
            'form_data': form_data,
        },
    )


def _issue_otp_for_user(user):
    profile, _ = DistributorProfile.objects.get_or_create(user=user)
    otp_code = f"{random.randint(100000, 999999)}"
    profile.otp = otp_code
    profile.save()
    return otp_code


def generate_otp_view(request):
    email_prefill = ''
    session_user_id = request.session.get('otp_reset_user_id')
    if session_user_id:
        existing_user = User.objects.filter(pk=session_user_id).first()
        if existing_user:
            email_prefill = existing_user.email or existing_user.username

    if request.method == 'POST':
        email = request.POST.get('email', '').strip().lower()
        email_prefill = email

        if not email:
            messages.error(request, "Please enter your registered email address.")
            return render(request, 'billing_app/forgot_password.html', {'email': email_prefill})

        user = (
            User.objects.filter(username__iexact=email).first()
            or User.objects.filter(email__iexact=email).first()
        )
        if not user:
            messages.error(request, "No distributor account found with this email.")
            return render(request, 'billing_app/forgot_password.html', {'email': email_prefill})

        otp_code = _issue_otp_for_user(user)
        request.session['otp_reset_user_id'] = user.pk

        print(f"[OTP DEBUG] Reset OTP for {email}: {otp_code}")
        messages.success(request, f"OTP sent to {email}. (Dev OTP: {otp_code})")
        return redirect('verify_otp')

    return render(request, 'billing_app/forgot_password.html', {'email': email_prefill})


def verify_otp_view(request):
    user_id = request.session.get('otp_reset_user_id')
    target_user = User.objects.filter(pk=user_id).first() if user_id else None

    if not target_user:
        messages.error(request, "Session expired or email not requested. Please request an OTP first.")
        return redirect('send_otp')

    profile, _ = DistributorProfile.objects.get_or_create(user=target_user)

    if request.method == 'POST':
        action = request.POST.get('action', 'verify')

        if action == 'resend':
            otp_code = _issue_otp_for_user(target_user)
            print(f"[OTP DEBUG] Resent OTP for {target_user.email}: {otp_code}")
            messages.info(request, f"New OTP sent! (Dev OTP: {otp_code})")
            return redirect('verify_otp')

        entered_otp = request.POST.get('otp', '').strip()
        new_password = request.POST.get('new_password', '')
        confirm_password = request.POST.get('confirm_password', '')

        if not entered_otp:
            messages.error(request, "Please enter the 6-digit OTP.")
            return render(request, 'billing_app/verify_otp.html', {'user_obj': target_user})

        if not profile.otp or entered_otp != profile.otp:
            messages.error(request, "Invalid OTP. Please check or click Resend OTP.")
            return render(request, 'billing_app/verify_otp.html', {'user_obj': target_user})

        if len(new_password) < 6:
            messages.error(request, "New password must be at least 6 characters long.")
            return render(request, 'billing_app/verify_otp.html', {'user_obj': target_user})

        if new_password != confirm_password:
            messages.error(request, "New password and confirm password do not match.")
            return render(request, 'billing_app/verify_otp.html', {'user_obj': target_user})

        target_user.set_password(new_password)
        target_user.save()

        profile.otp = None
        profile.is_verified = True
        profile.save()

        request.session.pop('otp_reset_user_id', None)
        messages.success(request, "OTP verified and password reset successfully! Please login.")
        return redirect('login')

    return render(request, 'billing_app/verify_otp.html', {'user_obj': target_user})


def _parse_product_inputs(request):
    name = request.POST.get('name', '').strip()
    category = request.POST.get('category', '').strip()
    price_raw = request.POST.get('price', '').strip()
    stock_raw = request.POST.get('stock', '').strip()
    gst_raw = request.POST.get('gst_rate', '0').strip()

    errors = []
    if not name:
        errors.append("Product name is required.")

    try:
        price = Decimal(price_raw)
        if price <= Decimal('0'):
            errors.append("Price must be greater than 0.")
    except (InvalidOperation, ValueError):
        price = None
        errors.append("Enter a valid numeric price.")

    try:
        stock = int(stock_raw)
        if stock < 0:
            errors.append("Stock cannot be negative.")
    except ValueError:
        stock = None
        errors.append("Enter a valid whole number for stock.")

    try:
        gst_rate = Decimal(gst_raw if gst_raw != '' else '0')
        if gst_rate < Decimal('0') or gst_rate > Decimal('100'):
            errors.append("GST rate must be between 0 and 100.")
    except (InvalidOperation, ValueError):
        gst_rate = Decimal('0.00')
        errors.append("Enter a valid GST rate.")

    return {
        'name': name,
        'category': category,
        'price': price,
        'stock': stock,
        'gst_rate': gst_rate,
    }, errors

@login_required(login_url='login')
def product_list_view(request):
    query = request.GET.get('q', '').strip()
    products_qs = Product.objects.filter(distributor=request.user).order_by('-id')

    if query:
        products_qs = products_qs.filter(
            Q(name__icontains=query) | Q(category__icontains=query)
        )

    paginator = Paginator(products_qs, 8)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    return render(
        request,
        'billing_app/product_list.html',
        {
            'page_obj': page_obj,
            'products': page_obj.object_list,
            'query': query,
        },
    )

@login_required(login_url='login')
def add_product_view(request):
    form_data = {'name': '', 'category': '', 'price': '', 'stock': '', 'gst_rate': '0.00'}

    if request.method == 'POST':
        parsed, errors = _parse_product_inputs(request)
        form_data = {
            'name': parsed['name'],
            'category': parsed['category'],
            'price': request.POST.get('price', ''),
            'stock': request.POST.get('stock', ''),
            'gst_rate': request.POST.get('gst_rate', '0.00'),
        }

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            created = Product.objects.create(
                distributor=request.user,
                name=parsed['name'],
                category=parsed['category'],
                price=parsed['price'],
                stock=parsed['stock'],
                gst_rate=parsed['gst_rate'],
            )
            print(
                "SAVED/FETCHED USER:",
                request.user.id,
                request.user.username,
                "CREATED_ID:",
                created.id,
                "ALL PRODUCTS:",
                list(Product.objects.values_list("id", "name", "distributor_id")),
            )
            messages.success(request, f"Product '{parsed['name']}' added successfully.")
            return redirect('product_list')

    return render(
        request,
        'billing_app/product_form.html',
        {'form_data': form_data, 'product': None, 'mode': 'add'},
    )


@login_required(login_url='login')
def product_list_view(request):
    query = request.GET.get('q', '').strip()
    products_qs = Product.objects.filter(distributor=request.user).order_by('-created_at', '-id')

    if query:
        products_qs = products_qs.filter(
            Q(name__icontains=query) | Q(category__icontains=query)
        )

    paginator = Paginator(products_qs, 8)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    print(
        "SAVED/FETCHED USER:",
        request.user.id,
        request.user.username,
        "FILTERED_COUNT:",
        products_qs.count(),
        "ALL PRODUCTS:",
        list(Product.objects.values_list("id", "name", "distributor_id")),
    )

    return render(
        request,
        'billing_app/product_list.html',
        {
            'page_obj': page_obj,
            'products': page_obj.object_list,
            'query': query,
        },
    )


@login_required(login_url='login')
def product_create_view(request):
    return add_product_view(request)

@login_required(login_url='login')
def update_product(request, pk):
    product = get_object_or_404(Product, pk=pk, distributor=request.user)
    form_data = {
        'name': product.name,
        'category': product.category,
        'price': product.price,
        'stock': product.stock,
        'gst_rate': product.gst_rate,
    }

    if request.method == 'POST':
        parsed, errors = _parse_product_inputs(request)
        form_data = {
            'name': parsed['name'],
            'category': parsed['category'],
            'price': request.POST.get('price', ''),
            'stock': request.POST.get('stock', ''),
            'gst_rate': request.POST.get('gst_rate', '0.00'),
        }

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            product.name = parsed['name']
            product.category = parsed['category']
            product.price = parsed['price']
            product.stock = parsed['stock']
            product.gst_rate = parsed['gst_rate']
            product.save()
            messages.success(request, f"Product '{product.name}' updated successfully.")
            return redirect('product_list')

    return render(
        request,
        'billing_app/product_form.html',
        {'form_data': form_data, 'product': product, 'mode': 'edit'},
    )


@login_required(login_url='login')
def delete_product(request, pk):
    product = get_object_or_404(Product, pk=pk, distributor=request.user)
    if request.method == 'POST':
        product_name = product.name
        try:
            product.delete()
            messages.success(request, f"Product '{product_name}' deleted successfully.")
        except ProtectedError:
            messages.error(
                request,
                f"Cannot delete '{product_name}' because it is already used in existing invoices.",
            )
    return redirect('product_list')


@login_required(login_url='login')
def customer_list_view(request):
    query = request.GET.get('q', '')
    if query:
        customers = (
            Customer.objects.filter(distributor=request.user, name__icontains=query)
            | Customer.objects.filter(distributor=request.user, phone__icontains=query)
        )
    else:
        customers = Customer.objects.filter(distributor=request.user).order_by('-created_at')
    return render(request, 'billing_app/customer_list.html', {'customers': customers, 'query': query})


@login_required(login_url='login')
def update_customer_view(request, pk):
    customer = get_object_or_404(Customer, pk=pk, distributor=request.user)
    if request.method == 'POST':
        customer.name = request.POST.get('name')
        customer.email = request.POST.get('email')
        customer.phone = request.POST.get('phone')
        customer.address = request.POST.get('address')
        customer.save()
        messages.success(request, "Customer updated successfully!")
        return redirect('customer_list')
    return render(request, 'billing_app/update_customer.html', {'customer': customer})


@login_required(login_url='login')
def delete_customer_view(request, pk):
    customer = get_object_or_404(Customer, pk=pk, distributor=request.user)
    if request.method == 'POST':
        customer.delete()
        messages.success(request, "Customer deleted successfully!")
    return redirect('customer_list')


@login_required(login_url='login')
@transaction.atomic
def create_bill_view(request):
    products = Product.objects.filter(distributor=request.user, stock__gt=0).order_by('name')

    if request.method == 'POST':
        customer_name = request.POST.get('customer_name', '').strip()
        customer_phone = request.POST.get('customer_phone', '').strip()
        customer_address = request.POST.get('customer_address', '').strip()

        product_ids = request.POST.getlist('product_id')
        quantities = request.POST.getlist('quantity')

        if not customer_name or not customer_phone:
            messages.error(request, "Customer name and phone number are required.")
            return redirect('create_bill')

        if not product_ids:
            messages.error(request, "Please select at least one product.")
            return redirect('create_bill')

        customer, created = Customer.objects.get_or_create(
            distributor=request.user,
            phone=customer_phone,
            defaults={'name': customer_name, 'address': customer_address},
        )
        if not created:
            customer.name = customer_name
            if customer_address:
                customer.address = customer_address
            customer.save()

        inv_number = f"INV-{timezone.now().strftime('%Y%m%d%H%M%S')}"
        invoice = Invoice.objects.create(
            distributor=request.user,
            customer=customer,
            invoice_number=inv_number,
        )

        subtotal_sum = Decimal('0.00')
        gst_sum = Decimal('0.00')
        items_created = 0

        for prod_id, qty_raw in zip(product_ids, quantities):
            if not prod_id:
                continue
            try:
                qty = int(qty_raw)
                if qty <= 0:
                    continue
                product = Product.objects.select_for_update().get(
                    pk=int(prod_id),
                    distributor=request.user,
                )
            except (ValueError, Product.DoesNotExist):
                continue

            if qty > product.stock:
                transaction.set_rollback(True)
                messages.error(
                    request,
                    f'Insufficient stock for "{product.name}" (Available: {product.stock}).',
                )
                return redirect('create_bill')

            unit_price = Decimal(str(product.price))
            gst_rate = Decimal(str(product.gst_rate))
            line_sub = unit_price * qty
            line_gst = (line_sub * gst_rate) / Decimal('100')

            InvoiceItem.objects.create(
                invoice=invoice,
                product=product,
                quantity=qty,
                unit_price=unit_price,
                gst_rate=gst_rate,
            )

            product.stock -= qty
            product.save()

            subtotal_sum += line_sub
            gst_sum += line_gst
            items_created += 1

        if items_created == 0:
            transaction.set_rollback(True)
            messages.error(request, "Please enter a valid quantity for at least one product.")
            return redirect('create_bill')

        invoice.subtotal = subtotal_sum.quantize(Decimal('0.01'))
        invoice.gst_amount = gst_sum.quantize(Decimal('0.01'))
        invoice.total_amount = (subtotal_sum + gst_sum).quantize(Decimal('0.01'))
        invoice.save()

        messages.success(request, f"Invoice #{invoice.invoice_number} created successfully!")
        return redirect('bill_detail', bill_id=invoice.pk)

    return render(request, 'billing_app/create_bill.html', {'products': products})


@login_required(login_url='login')
def bill_detail_view(request, bill_id):
    invoice = get_object_or_404(
        Invoice.objects.select_related('customer', 'distributor').prefetch_related('items__product'),
        pk=bill_id,
        distributor=request.user,
    )

    items_list = list(invoice.items.all())
    inv_label = invoice.invoice_number or f"Bill #{invoice.pk}"

    qr_lines = [
        "ADVANCE BILLING SYSTEM",
        f"Invoice: {inv_label}",
        f"Date: {invoice.created_at.strftime('%d %b %Y, %I:%M %p')}",
        f"Customer: {invoice.customer.name}",
        f"Phone: {invoice.customer.phone}",
    ]
    if invoice.customer.address:
        qr_lines.append(f"Address: {invoice.customer.address}")

    qr_lines.append("Items:")
    for item in items_list:
        unit_price = item.unit_price if getattr(item, 'unit_price', None) is not None else item.product.price
        line_amt = (
            item.line_total
            if getattr(item, 'line_total', None) is not None
            else item.total_amount
            if getattr(item, 'total_amount', None) is not None
            else ""
        )
        line_str = f"- {item.product.name} x{item.quantity} @ Rs.{unit_price}"
        if line_amt != "":
            line_str += f" = Rs.{line_amt}"
        qr_lines.append(line_str)

    if getattr(invoice, 'subtotal', None) is not None:
        qr_lines.append(f"Subtotal: Rs.{invoice.subtotal}")
    if getattr(invoice, 'gst_amount', None) is not None:
        qr_lines.append(f"GST: Rs.{invoice.gst_amount}")
    qr_lines.append(f"Total Amount: Rs.{invoice.total_amount}")

    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=6,
        border=3,
    )
    qr.add_data("\n".join(qr_lines))
    qr.make(fit=True)

    img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
    buffer = BytesIO()
    img.save(buffer, format="PNG")
    qr_base64 = base64.b64encode(buffer.getvalue()).decode("utf-8")

    return render(
        request,
        'billing_app/bill_detail.html',
        {
            'invoice': invoice,
            'qr_base64': qr_base64,
        },
    )


@login_required(login_url='login')
def order_history_view(request):
    invoices = (
        Invoice.objects.filter(distributor=request.user)
        .select_related('customer')
        .prefetch_related('items__product')
        .order_by('-created_at')
    )
    return render(request, 'billing_app/order_history.html', {'invoices': invoices})

from decimal import Decimal, InvalidOperation
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from .forms import InvoiceCreateForm, InvoiceItemForm
from .models import InvoiceItem, Product

from decimal import Decimal, InvalidOperation
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import redirect, render
from .models import Customer, Invoice, InvoiceItem, Product


@login_required(login_url='login')
def create_invoice(request):
    customers = Customer.objects.filter(distributor=request.user).order_by('name')
    products = Product.objects.filter(distributor=request.user).order_by('name')

    if request.method == 'POST':
        selected_customer_id = request.POST.get('customer_id', '').strip()
        customer_name = request.POST.get('customer_name', '').strip()
        customer_phone = request.POST.get('customer_phone', '').strip()
        customer_address = request.POST.get('customer_address', '').strip()

        product_ids = request.POST.getlist('product_id')
        quantities = request.POST.getlist('quantity')

        customer = None
        if selected_customer_id:
            customer = customers.filter(pk=selected_customer_id).first()
            if customer:
                customer_name = customer.name
                customer_phone = customer_phone or (customer.phone or '')
                customer_address = customer_address or (customer.address or '')

        if not customer_name:
            messages.error(request, "Please select a registered customer or enter customer name.")
            return render(request, 'billing_app/create_invoice.html', {
                'customers': customers,
                'products': products,
            })

        if not customer:
            customer, _ = Customer.objects.get_or_create(
                distributor=request.user,
                name=customer_name,
                defaults={
                    'phone': customer_phone,
                    'address': customer_address,
                }
            )

        items_to_create = []
        subtotal = Decimal('0.00')
        total_gst = Decimal('0.00')

        for pid, qty_raw in zip(product_ids, quantities):
            if not pid:
                continue
            try:
                qty = int(qty_raw)
                if qty <= 0:
                    continue
            except (ValueError, TypeError):
                continue

            product = products.filter(pk=pid).first()
            if not product:
                continue

            if product.stock < qty:
                messages.error(request, f"Insufficient stock for '{product.name}' (Available: {product.stock}).")
                return render(request, 'billing_app/create_invoice.html', {
                    'customers': customers,
                    'products': products,
                })

            line_sub = product.price * qty
            line_gst = (line_sub * (product.gst_rate or Decimal('0.00'))) / Decimal('100')
            subtotal += line_sub
            total_gst += line_gst
            items_to_create.append((product, qty, product.price, product.gst_rate or Decimal('0.00')))

        if not items_to_create:
            messages.error(request, "Please select at least one valid product with quantity.")
            return render(request, 'billing_app/create_invoice.html', {
                'customers': customers,
                'products': products,
            })

        grand_total = subtotal + total_gst

        with transaction.atomic():
            invoice = Invoice.objects.create(
                distributor=request.user,
                customer=customer,
                invoice_number=f"INV-{request.user.id}-{Invoice.objects.count() + 1001}",
                subtotal=subtotal,
                gst_amount=total_gst,
                total_amount=grand_total,
            )
            for product, qty, unit_price, gst_rate in items_to_create:
                InvoiceItem.objects.create(
                    invoice=invoice,
                    product=product,
                    quantity=qty,
                    unit_price=unit_price,
                    gst_rate=gst_rate,
                )
                product.stock -= qty
                product.save(update_fields=['stock'])

        messages.success(request, f"Invoice {invoice.invoice_number} generated successfully!")
        return redirect('invoice_detail', invoice_id=invoice.id)

    return render(request, 'billing_app/create_invoice.html', {
        'customers': customers,
        'products': products,
    })

from decimal import Decimal, InvalidOperation
from io import BytesIO
import time

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import F
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import get_template
from xhtml2pdf import pisa

from .models import Customer, Invoice, InvoiceItem, Product


def _generate_invoice_number():
    return f"INV-{int(time.time())}"

from django.db.models import Q


@login_required
def create_invoice(request):
    customers = Customer.objects.filter(distributor=request.user).order_by('name')
    products = Product.objects.filter(distributor=request.user).order_by('name')

    if request.method == 'POST':
        customer_name = (request.POST.get('customer_name') or '').strip()
        customer_phone = (request.POST.get('customer_phone') or '').strip()
        customer_address = (request.POST.get('customer_address') or '').strip()
        invoice_number = (request.POST.get('invoice_number') or '').strip() or _generate_invoice_number()

        product_ids = request.POST.getlist('product_id[]')
        quantities = request.POST.getlist('quantity[]')
        discounts = request.POST.getlist('discount[]')

        if not customer_name:
            messages.error(request, "Customer name enter karo.")
            return render(request, 'billing_app/create_invoice.html', {
                'customers': customers,
                'products': products,
            })

        if not product_ids:
            messages.error(request, "Kam se kam ek product add karo.")
            return render(request, 'billing_app/create_invoice.html', {
                'customers': customers,
                'products': products,
            })

        try:
            with transaction.atomic():
                customer = Customer.objects.filter(
                    distributor=request.user,
                    name__iexact=customer_name,
                ).first()

                if customer is None:
                    customer = Customer.objects.create(
                        distributor=request.user,
                        name=customer_name,
                        phone=customer_phone,
                        address=customer_address,
                    )
                else:
                    updated_fields = []
                    if customer_phone and customer.phone != customer_phone:
                        customer.phone = customer_phone
                        updated_fields.append('phone')
                    if customer_address and customer.address != customer_address:
                        customer.address = customer_address
                        updated_fields.append('address')
                    if updated_fields:
                        customer.save(update_fields=updated_fields)

                invoice = Invoice.objects.create(
                    distributor=request.user,
                    customer=customer,
                    invoice_number=invoice_number,
                )

                subtotal_sum = Decimal('0.00')
                discount_sum = Decimal('0.00')
                gst_sum = Decimal('0.00')
                total_sum = Decimal('0.00')
                created_any = False

                for idx, prod_id in enumerate(product_ids):
                    if not prod_id:
                        continue

                    qty = int(quantities[idx]) if idx < len(quantities) and quantities[idx] else 0
                    if qty <= 0:
                        continue

                    raw_disc = discounts[idx] if idx < len(discounts) and discounts[idx] else '0.00'
                    disc = Decimal(raw_disc)
                    if disc < Decimal('0.00'):
                        disc = Decimal('0.00')

                    product = Product.objects.select_for_update().get(
                        id=prod_id,
                        distributor=request.user,
                    )

                    if product.stock < qty:
                        raise ValueError(f"'{product.name}' ka sirf {product.stock} stock available hai.")

                    product.stock = F('stock') - qty
                    product.save(update_fields=['stock'])

                    unit_price = product.price
                    gst_rate = product.gst_rate

                    line_sub = unit_price * qty
                    line_taxable = line_sub - disc if (line_sub - disc) > Decimal('0.00') else Decimal('0.00')
                    line_gst = (line_taxable * gst_rate) / Decimal('100')
                    line_tot = line_taxable + line_gst

                    InvoiceItem.objects.create(
                        invoice=invoice,
                        product=product,
                        quantity=qty,
                        unit_price=unit_price,
                        discount=disc,
                        gst_rate=gst_rate,
                    )

                    subtotal_sum += line_sub
                    discount_sum += disc
                    gst_sum += line_gst
                    total_sum += line_tot
                    created_any = True

                if not created_any:
                    raise ValueError("Valid quantity ke saath kam se kam ek item chuno.")

                invoice.subtotal = subtotal_sum
                invoice.discount_amount = discount_sum
                invoice.gst_amount = gst_sum
                invoice.total_amount = total_sum
                invoice.save(update_fields=['subtotal', 'discount_amount', 'gst_amount', 'total_amount'])

            messages.success(
                request,
                f"Invoice #{invoice.invoice_number} successfully save ho gaya! Total: ₹{invoice.total_amount:.2f}"
            )
            return redirect('invoice_detail', invoice_id=invoice.id)

        except (ValueError, InvalidOperation) as exc:
            messages.error(request, str(exc))

    return render(request, 'billing_app/create_invoice.html', {
        'customers': customers,
        'products': products,
    })

def _build_invoice_qr_payload(invoice, items):
    product_summary_parts = []
    total_qty = 0

    for item in items:
        qty = item.quantity or 0
        total_qty += qty
        prod_name = item.product.name if item.product else "Item"
        product_summary_parts.append(f"{prod_name} (x{qty})")

    product_summary = ", ".join(product_summary_parts) if product_summary_parts else "No Items"
    customer_name = invoice.customer.name if invoice.customer else "Walk-in Customer"
    created_str = invoice.created_at.strftime("%d-%b-%Y") if invoice.created_at else ""

    qr_text = (
        f"Invoice: {invoice.invoice_number}\n"
        f"Customer: {customer_name}\n"
        f"Date: {created_str}\n"
        f"Items Count: {total_qty}\n"
        f"Products: {product_summary}\n"
        f"Total Bill: Rs. {invoice.total_amount:.2f}"
    )

    qr = qrcode.QRCode(version=1, box_size=4, border=2)
    qr.add_data(qr_text)
    qr.make(fit=True)

    img = qr.make_image(fill_color="black", back_color="white")
    buffer = BytesIO()
    img.save(buffer, format="PNG")
    qr_base64 = base64.b64encode(buffer.getvalue()).decode("utf-8")

    return {
        "invoice": invoice,
        "items": items,
        "customer_name": customer_name,
        "product_count": total_qty,
        "product_summary": product_summary,
        "total_bill": invoice.total_amount,
        "date": invoice.created_at,
        "qr_base64": qr_base64,
    }


@login_required
def invoice_list_view(request):
    query = (request.GET.get("q") or "").strip()

    invoices_qs = (
        Invoice.objects.filter(distributor=request.user)
        .select_related("customer", "distributor")
        .prefetch_related("items__product")
        .order_by("-created_at")
    )

    if query:
        invoices_qs = invoices_qs.filter(
            Q(invoice_number__icontains=query)
            | Q(customer__name__icontains=query)
            | Q(customer__phone__icontains=query)
            | Q(items__product__name__icontains=query)
        ).distinct()

    paginator = Paginator(invoices_qs, 10)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    invoice_rows = []
    for inv in page_obj:
        items_list = list(inv.items.all())
        invoice_rows.append(_build_invoice_qr_payload(inv, items_list))

    return render(request, "billing_app/invoice_list.html", {
        "page_obj": page_obj,
        "invoice_rows": invoice_rows,
        "search_query": query,
    })


@login_required
def invoice_detail_view(request, invoice_id):
    invoice = get_object_or_404(
        Invoice.objects.select_related('customer', 'distributor').prefetch_related('items__product'),
        id=invoice_id,
        distributor=request.user,
    )
    items_list = list(invoice.items.all())
    payload = _build_invoice_qr_payload(invoice, items_list)

    return render(request, 'billing_app/invoice_detail.html', {
        'invoice': invoice,
        'items': items_list,
        'distributor': invoice.distributor,
        'customer': invoice.customer,
        'product_count': payload['product_count'],
        'product_summary': payload['product_summary'],
        'qr_base64': payload['qr_base64'],
    })
@login_required
def invoice_pdf(request, invoice_id):
    invoice = get_object_or_404(
        Invoice.objects.select_related("customer", "distributor").prefetch_related("items__product"),
        id=invoice_id,
        distributor=request.user,
    )
    items_list = list(invoice.items.all())
    total_qty = sum(item.quantity for item in items_list)
    payload = _build_invoice_qr_payload(invoice, items_list)

    template = get_template("billing_app/invoice_pdf.html")
    html = template.render({
        "invoice": invoice,
        "items": items_list,
        "distributor": invoice.distributor,
        "customer": invoice.customer,
        "total_qty": total_qty,
        "product_count": payload.get("product_count", total_qty),
        "product_summary": payload.get("product_summary", ""),
        "qr_base64": payload.get("qr_base64", ""),
    })

    pdf_buffer = BytesIO()
    pisa_status = pisa.pisaDocument(BytesIO(html.encode("UTF-8")), pdf_buffer)

    if pisa_status.err:
        return HttpResponse("PDF generate karne mein error aaya.", status=500)

    disposition = "attachment" if request.GET.get("download") == "1" else "inline"
    response = HttpResponse(pdf_buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'{disposition}; filename="invoice_{invoice.invoice_number or invoice.pk}.pdf"'
    return response


@login_required
def invoice_detail_view(request, invoice_id):
    context = _build_invoice_context(request, invoice_id)
    if "total_qty" not in context:
        items_list = context.get("items", [])
        context["total_qty"] = sum(getattr(item, "quantity", 0) for item in items_list)
    return render(request, "billing_app/invoice_detail.html", context)


import json
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .models import DistributorProfile

User = get_user_model()


def _is_valid_email(email: str) -> bool:
    if "@" not in email:
        return False
    local, _, domain = email.partition("@")
    return bool(local and domain and "." in domain)


@csrf_exempt
@require_http_methods(["GET", "POST"])
def api_admin_register(request):
    if request.method == "GET":
        return JsonResponse(
            {
                "success": True,
                "endpoint": "/api/admin/register/",
                "method": "POST",
                "required_fields": ["username", "email", "password"],
                "optional_fields": ["full_name", "phone"],
            },
            status=200,
        )

    try:
        if request.content_type and "application/json" in request.content_type:
            data = json.loads(request.body.decode("utf-8") or "{}")
        else:
            data = request.POST
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(
            {"success": False, "message": "Invalid JSON payload."},
            status=400,
        )

    if not hasattr(data, "get"):
        return JsonResponse(
            {"success": False, "message": "Request body must be a JSON object or form data."},
            status=400,
        )

    username = (data.get("username") or "").strip()
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    full_name = (data.get("full_name") or "").strip()
    phone = (data.get("phone") or "").strip()

    errors = {}
    if not username:
        errors["username"] = "Username is required."
    elif len(username) < 3:
        errors["username"] = "Username must be at least 3 characters long."
    elif User.objects.filter(username__iexact=username).exists():
        errors["username"] = "Username already exists."

    if not email:
        errors["email"] = "Email is required."
    elif not _is_valid_email(email):
        errors["email"] = "Enter a valid email address."
    elif User.objects.filter(email__iexact=email).exists():
        errors["email"] = "Email is already registered."

    if not password:
        errors["password"] = "Password is required."
    elif len(password) < 6:
        errors["password"] = "Password must be at least 6 characters long."

    if phone and len(phone) > 15:
        errors["phone"] = "Phone number must be 15 characters or fewer."

    if errors:
        return JsonResponse(
            {"success": False, "message": "Validation failed.", "errors": errors},
            status=400,
        )

    try:
        with transaction.atomic():
            user = User.objects.create_user(
                username=username,
                email=email,
                password=password,
            )

            if full_name:
                parts = full_name.split(" ", 1)
                user.first_name = parts[0]
                if len(parts) > 1:
                    user.last_name = parts[1]

            user.is_staff = True
            user.save()

            profile, _ = DistributorProfile.objects.get_or_create(
                user=user,
                defaults={"phone": phone, "is_verified": True},
            )
            if phone and profile.phone != phone:
                profile.phone = phone
                profile.save(update_fields=["phone"])
    except IntegrityError:
        return JsonResponse(
            {"success": False, "message": "User with this username or email already exists."},
            status=400,
        )

    return JsonResponse(
        {
            "success": True,
            "message": "Admin user registered successfully.",
            "data": {
                "id": user.id,
                "username": user.username,
                "email": user.email,
                "full_name": user.get_full_name(),
                "phone": profile.phone,
                "is_staff": user.is_staff,
            },
        },
        status=201,
    )


def admin_register_page(request):
    return render(request, "billing_app/admin_register.html")

import random
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from .models import DistributorProfile

User = get_user_model()


def _generate_otp() -> str:
    return f"{random.randint(100000, 999999)}"


def _find_admin_user(identifier: str):
    cleaned = (identifier or "").strip()
    if not cleaned:
        return None
    user = (
        User.objects.filter(email__iexact=cleaned).first()
        or User.objects.filter(username__iexact=cleaned).first()
    )
    if user and (user.is_staff or user.is_superuser):
        return user
    return None


@require_http_methods(["GET", "POST"])
def forgot_password_view(request):
    if request.method == "POST":
        identifier = request.POST.get("email", "").strip()
        user = _find_admin_user(identifier)

        if not user:
            messages.error(request, "No admin account found with that email or username.")
            return redirect("forgot_password")

        profile, _ = DistributorProfile.objects.get_or_create(
            user=user,
            defaults={"phone": "", "is_verified": True},
        )
        otp = _generate_otp()
        profile.otp = otp
        profile.save(update_fields=["otp"])

        request.session["recovery_user_id"] = user.id

        # Task 2 mein yahan email sending function connect hoga:
        # send_recovery_otp_email(user, otp)

        messages.success(
            request,
            "OTP generated for password recovery. Please enter the OTP to reset your password.",
        )
        return redirect("reset_password")

    return render(request, "billing_app/forgot_password.html")


@require_http_methods(["GET", "POST"])
def reset_password_view(request):
    recovery_user_id = request.session.get("recovery_user_id")
    if not recovery_user_id:
        messages.error(request, "Please request a password recovery OTP first.")
        return redirect("forgot_password")

    user = User.objects.filter(id=recovery_user_id).first()
    profile = DistributorProfile.objects.filter(user=user).first() if user else None

    if not user or not profile:
        request.session.pop("recovery_user_id", None)
        messages.error(request, "Invalid recovery session. Please try again.")
        return redirect("forgot_password")

    if request.method == "POST":
        otp_input = (request.POST.get("otp") or "").strip()
        new_password = request.POST.get("new_password") or ""
        confirm_password = request.POST.get("confirm_password") or ""

        if not otp_input or profile.otp != otp_input:
            messages.error(request, "Invalid or expired OTP.")
            return redirect("reset_password")

        if len(new_password) < 6:
            messages.error(request, "New password must be at least 6 characters long.")
            return redirect("reset_password")

        if new_password != confirm_password:
            messages.error(request, "Passwords do not match.")
            return redirect("reset_password")

        user.set_password(new_password)
        user.save()

        profile.otp = None
        profile.save(update_fields=["otp"])
        request.session.pop("recovery_user_id", None)

        messages.success(request, "Password reset successful! You can now log in.")
        return redirect("login")

    return render(request, "billing_app/reset_password.html", {"user": user})

from django.conf import settings
from django.core.mail import send_mail


def send_recovery_otp_email(user, otp: str) -> bool:
    if not user.email:
        return False

    subject = "Password Recovery OTP | Advance Billing System"
    message = (
        f"Hello {user.get_full_name() or user.username},\n\n"
        f"Your One-Time Password (OTP) to reset your admin password is: {otp}\n\n"
        f"Please enter this OTP on the password reset page to set a new password.\n"
        f"If you did not request this, please ignore this email.\n\n"
        f"Regards,\n"
        f"Advance Billing System"
    )
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", settings.EMAIL_HOST_USER)

    send_mail(
        subject=subject,
        message=message,
        from_email=from_email,
        recipient_list=[user.email],
        fail_silently=False,
    )
    return True

import random
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from .models import DistributorProfile

User = get_user_model()


def _generate_otp() -> str:
    return f"{random.randint(100000, 999999)}"


def _find_admin_user(identifier: str):
    cleaned = (identifier or "").strip()
    if not cleaned:
        return None
    user = (
        User.objects.filter(email__iexact=cleaned).first()
        or User.objects.filter(username__iexact=cleaned).first()
    )
    if user and (user.is_staff or user.is_superuser):
        return user
    return None


def send_recovery_otp_email(user, otp: str) -> bool:
    if not user.email:
        return False

    subject = "Password Recovery OTP | Advance Billing System"
    message = (
        f"Hello {user.get_full_name() or user.username},\n\n"
        f"Your One-Time Password (OTP) to reset your admin password is: {otp}\n\n"
        f"Please enter this OTP on the password reset page to set a new password.\n"
        f"If you did not request this, please ignore this email.\n\n"
        f"Regards,\n"
        f"Advance Billing System"
    )
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None) or getattr(settings, "EMAIL_HOST_USER", "")

    send_mail(
        subject=subject,
        message=message,
        from_email=from_email,
        recipient_list=[user.email],
        fail_silently=False,
    )
    return True


@require_http_methods(["GET", "POST"])
def forgot_password_view(request):
    if request.method == "POST":
        identifier = (request.POST.get("email") or request.POST.get("identifier") or "").strip()
        user = _find_admin_user(identifier)

        if not user:
            messages.error(request, "No admin account found with that email or username.")
            return redirect("forgot_password")

        if not user.email:
            messages.error(request, "This admin account does not have an email address configured.")
            return redirect("forgot_password")

        profile, _ = DistributorProfile.objects.get_or_create(
            user=user,
            defaults={"phone": "", "is_verified": True},
        )
        otp = _generate_otp()
        profile.otp = otp
        profile.save(update_fields=["otp"])

        try:
            send_recovery_otp_email(user, otp)
        except Exception:
            messages.error(
                request,
                "Unable to send OTP email right now. Please check email configuration.",
            )
            return redirect("forgot_password")

        request.session["recovery_user_id"] = user.id
        messages.success(request, f"A 6-digit OTP has been sent to {user.email}.")
        return redirect("reset_password")

    return render(request, "billing_app/forgot_password.html")



import re
from django.contrib import messages
from django.contrib.auth import authenticate, get_user_model, login
from django.shortcuts import redirect, render

from .models import DistributorProfile

User = get_user_model()


def _normalize_phone(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def _find_user_by_email_or_mobile(identifier: str):
    cleaned = (identifier or "").strip()
    if not cleaned:
        return None

    # 1. Primary: Email se check karoshboard
    user_by_email = User.objects.filter(email__iexact=cleaned).first()
    if user_by_email:
        return user_by_email

    # 2. Secondary: Mobile number se check karo (DistributorProfile.phone)
    digits = _normalize_phone(cleaned)
    if len(digits) >= 7:
        last_ten = digits[-10:]
        profile = (
            DistributorProfile.objects.select_related("user")
            .filter(phone__icontains=last_ten)
            .first()
        )
        if profile and profile.user:
            return profile.user

    return None


def _find_admin_user(identifier: str):
    user = _find_user_by_email_or_mobile(identifier)
    if user and (user.is_staff or user.is_superuser):
        return user
    return None



from django.contrib import messages
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from .models import DistributorProfile

User = get_user_model()


@login_required
def change_password_view(request):
    if request.method == "POST":
        current_password = request.POST.get("current_password") or ""
        new_password = request.POST.get("new_password") or ""
        confirm_password = request.POST.get("confirm_password") or ""

        if not current_password:
            messages.error(request, "Please enter your current password.")
            return redirect("change_password")

        if not request.user.check_password(current_password):
            messages.error(
                request,
                "Current password is incorrect. If you forgot it, use Forgot Password below.",
            )
            return redirect("change_password")

        if len(new_password) < 6:
            messages.error(request, "New password must be at least 6 characters long.")
            return redirect("change_password")

        if new_password != confirm_password:
            messages.error(request, "New password and confirm password do not match.")
            return redirect("change_password")

        if new_password == current_password:
            messages.warning(request, "New password should be different from your current password.")
            return redirect("change_password")

        request.user.set_password(new_password)
        request.user.save(update_fields=["password"])
        update_session_auth_hash(request, request.user)

        profile = DistributorProfile.objects.filter(user=request.user).first()
        if profile and profile.otp:
            profile.otp = None
            profile.save(update_fields=["otp"])

        messages.success(request, "Password updated successfully!")
        return redirect("dashboard")

    return render(request, "billing_app/change_password.html")


@require_http_methods(["GET", "POST"])
def reset_password_view(request):
    recovery_user_id = request.session.get("recovery_user_id")
    if not recovery_user_id:
        messages.error(request, "Please request a recovery OTP first.")
        return redirect("forgot_password")

    user = User.objects.filter(id=recovery_user_id).first()
    profile = DistributorProfile.objects.filter(user=user).first() if user else None

    if not user or not profile:
        request.session.pop("recovery_user_id", None)
        messages.error(request, "Recovery session expired or invalid. Please try again.")
        return redirect("forgot_password")

    if request.method == "POST":
        otp_input = (request.POST.get("otp") or "").strip()
        new_password = request.POST.get("new_password") or ""
        confirm_password = request.POST.get("confirm_password") or ""

        stored_otp = (profile.otp or "").strip()
        if not otp_input or not stored_otp or stored_otp != otp_input:
            messages.error(request, "Invalid OTP. Please check the code sent to your email.")
            return redirect("reset_password")

        if len(new_password) < 6:
            messages.error(request, "New password must be at least 6 characters long.")
            return redirect("reset_password")

        if new_password != confirm_password:
            messages.error(request, "New password and confirm password do not match.")
            return redirect("reset_password")

        user.set_password(new_password)
        user.save(update_fields=["password"])

        profile.otp = None
        profile.save(update_fields=["otp"])
        request.session.pop("recovery_user_id", None)

        messages.success(request, "Password reset successful! Please log in with your new password.")
        return redirect("login")

    return render(
        request,
        "billing_app/reset_password.html",
        {"recovery_email": user.email},
    )

import json
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from .models import Customer


@login_required
@require_POST
def customer_register_api(request):
    if request.content_type and "application/json" in request.content_type:
        try:
            data = json.loads(request.body.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse(
                {"success": False, "error": "Invalid JSON payload."},
                status=400,
            )
    else:
        data = request.POST

    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip()
    phone = (data.get("phone") or "").strip()
    address = (data.get("address") or "").strip()

    if not name or not phone:
        return JsonResponse(
            {"success": False, "error": "Customer name and phone number are required."},
            status=400,
        )

    if Customer.objects.filter(distributor=request.user, phone=phone).exists():
        return JsonResponse(
            {"success": False, "error": "A customer with this phone number already exists."},
            status=400,
        )

    customer = Customer.objects.create(
        distributor=request.user,
        name=name,
        email=email or None,
        phone=phone,
        address=address or None,
    )

    return JsonResponse(
        {
            "success": True,
            "message": "Customer registered successfully.",
            "customer": {
                "id": customer.id,
                "name": customer.name,
                "email": customer.email or "",
                "phone": customer.phone,
                "address": customer.address or "",
                "created_at": customer.created_at.isoformat(),
            },
        },
        status=201,
    )

@login_required
def customer_register_page(request):
    return render(request, "billing_app/customer_register.html")

from decimal import Decimal, InvalidOperation
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import Product


def _parse_product_data(request):
    name = (request.POST.get("name") or "").strip()
    category = (request.POST.get("category") or "").strip()
    raw_price = (request.POST.get("price") or "").strip()
    raw_stock = (request.POST.get("stock") or "").strip()
    raw_gst = (request.POST.get("gst_rate") or "0").strip()

    if not name or not raw_price or not raw_stock:
        return None, "Product name, price, and stock are required."

    try:
        price = Decimal(raw_price)
        gst_rate = Decimal(raw_gst or "0")
        stock = int(raw_stock)
    except (InvalidOperation, ValueError):
        return None, "Please enter valid numeric values for price, stock, and GST rate."

    if price < Decimal("0.00") or gst_rate < Decimal("0.00") or stock < 0:
        return None, "Price, stock, and GST rate cannot be negative."

    return {
        "name": name,
        "category": category,
        "price": price,
        "stock": stock,
        "gst_rate": gst_rate,
    }, None

@login_required
def product_update_view(request, pk):
    product = get_object_or_404(Product, pk=pk, distributor=request.user)

    if request.method == "POST":
        data, err = _parse_product_data(request)
        if err:
            messages.error(request, err)
            return render(request, "billing_app/product_form.html", {"mode": "update", "product": product, "form_data": request.POST})

        for field, value in data.items():
            setattr(product, field, value)
        product.save(update_fields=["name", "category", "price", "stock", "gst_rate"])
        messages.success(request, "Product updated successfully.")
        return redirect("product_list")

    return render(request, "billing_app/product_form.html", {"mode": "update", "product": product})


@login_required
@require_POST
def product_delete_view(request, pk):
    product = get_object_or_404(Product, pk=pk, distributor=request.user)
    try:
        product.delete()
        messages.success(request, "Product deleted successfully.")
    except IntegrityError:
        messages.error(request, "Cannot delete this product because it is already used in an invoice.")
    return redirect("product_list")


from decimal import Decimal
from io import BytesIO

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Sum
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from xhtml2pdf import pisa

from .models import Invoice


def _get_filtered_invoices(request):
    start_str = (request.GET.get("start_date") or "").strip()
    end_str = (request.GET.get("end_date") or "").strip()

    qs = (
        Invoice.objects.filter(distributor=request.user)
        .select_related("customer")
        .order_by("-created_at")
    )

    start_date = None
    end_date = None
    error_msg = None

    if start_str:
        try:
            start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
        except ValueError:
            error_msg = "Invalid start date format."

    if end_str:
        try:
            end_date = datetime.strptime(end_str, "%Y-%m-%d").date()
        except ValueError:
            error_msg = "Invalid end date format."

    if start_date and end_date and start_date > end_date:
        error_msg = "Start date cannot be after end date."

    if error_msg:
        return qs.none(), start_str, end_str, error_msg

    tz = timezone.get_current_timezone()

    if start_date:
        start_dt = timezone.make_aware(datetime.combine(start_date, time.min), tz)
        qs = qs.filter(created_at__gte=start_dt)

    if end_date:
        end_dt = timezone.make_aware(datetime.combine(end_date, time.max), tz)
        qs = qs.filter(created_at__lte=end_dt)

    return qs, start_str, end_str, None


@login_required
def admin_reports_view(request):
    invoices_qs, start_date, end_date, error_msg = _get_filtered_invoices(request)

    if error_msg:
        messages.error(request, error_msg)

    summary = invoices_qs.aggregate(
        total_invoices=Count("id"),
        total_collected=Sum("total_amount"),
        total_subtotal=Sum("subtotal"),
        total_discount=Sum("discount_amount"),
        total_gst=Sum("gst_amount"),
    )

    context = {
        "invoices": invoices_qs,
        "start_date": start_date,
        "end_date": end_date,
        "total_invoices": summary["total_invoices"] or 0,
        "total_collected": summary["total_collected"] or Decimal("0.00"),
        "total_subtotal": summary["total_subtotal"] or Decimal("0.00"),
        "total_discount": summary["total_discount"] or Decimal("0.00"),
        "total_gst": summary["total_gst"] or Decimal("0.00"),
    }
    return render(request, "billing_app/admin_reports.html", context)


@login_required
def download_invoice_report_pdf(request):
    invoices_qs, start_date, end_date, error_msg = _get_filtered_invoices(request)

    if error_msg:
        messages.error(request, error_msg)

    summary = invoices_qs.aggregate(
        total_invoices=Count("id"),
        total_collected=Sum("total_amount"),
        total_subtotal=Sum("subtotal"),
        total_discount=Sum("discount_amount"),
        total_gst=Sum("gst_amount"),
    )

    context = {
        "invoices": invoices_qs,
        "start_date": start_date,
        "end_date": end_date,
        "total_invoices": summary["total_invoices"] or 0,
        "total_collected": summary["total_collected"] or Decimal("0.00"),
        "total_subtotal": summary["total_subtotal"] or Decimal("0.00"),
        "total_discount": summary["total_discount"] or Decimal("0.00"),
        "total_gst": summary["total_gst"] or Decimal("0.00"),
        "generated_at": timezone.localtime(timezone.now()),
    }

    html = render(request, "billing_app/admin_reports_pdf.html", context).content.decode("utf-8")
    pdf_buffer = BytesIO()
    pisa_status = pisa.CreatePDF(src=html, dest=pdf_buffer, encoding="utf-8")

    if pisa_status.err:
        return HttpResponse("Error generating PDF report.", status=500)

    filename = "invoice_report.pdf"
    if start_date or end_date:
        filename = f"invoice_report_{start_date or 'start'}_to_{end_date or 'end'}.pdf"

    response = HttpResponse(pdf_buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response

from decimal import Decimal, InvalidOperation


def _parse_product_inputs(request):
    errors = []

    name = request.POST.get('name', '').strip()
    category = request.POST.get('category', '').strip() or 'General'
    price_raw = request.POST.get('price', '').strip()
    stock_raw = request.POST.get('stock', '').strip()
    gst_raw = request.POST.get('gst_rate', '0.00').strip()

    if not name:
        errors.append("Product name is required.")

    try:
        price = Decimal(price_raw)
        if price <= Decimal('0'):
            errors.append("Price must be greater than 0.")
    except (InvalidOperation, TypeError):
        price = Decimal('0.00')
        errors.append("Enter a valid numeric price.")

    try:
        stock = int(stock_raw)
        if stock < 0:
            errors.append("Stock cannot be negative.")
    except (ValueError, TypeError):
        stock = 0
        errors.append("Enter a valid integer stock quantity.")

    try:
        gst_rate = Decimal(gst_raw or '0.00')
        if gst_rate < Decimal('0') or gst_rate > Decimal('100'):
            errors.append("GST rate must be between 0 and 100.")
    except (InvalidOperation, TypeError):
        gst_rate = Decimal('0.00')
        errors.append("Enter a valid GST rate.")

    parsed = {
        'name': name,
        'category': category,
        'price': price,
        'stock': stock,
        'gst_rate': gst_rate,
    }
    return parsed, errors

from datetime import datetime


def _parse_report_dates(request):
    start_str = request.GET.get('start_date', '').strip()
    end_str = request.GET.get('end_date', '').strip()
    start_date = None
    end_date = None
    error = None

    if start_str:
        try:
            start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
        except ValueError:
            error = "Invalid start date."

    if end_str:
        try:
            end_date = datetime.strptime(end_str, '%Y-%m-%d').date()
        except ValueError:
            error = "Invalid end date."

    if start_date and end_date and start_date > end_date:
        error = "Start date cannot be after end date."

    return start_str, end_str, start_date, end_date, error

import time
from django.utils import timezone


def _generate_invoice_number():
    ts = timezone.localtime().strftime("%Y%m%d%H%M%S")
    millis = int((time.time() * 1000) % 1000)
    return f"INV-{ts}{millis:03d}"

from datetime import datetime
from django.contrib import messages


def _validate_report_dates(request):
    start_str = request.GET.get('start_date', '').strip()
    end_str = request.GET.get('end_date', '').strip()

    if not start_str or not end_str:
        return None, None, "Please select both Start Date and End Date."

    try:
        start_date = datetime.strptime(start_str, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_str, '%Y-%m-%d').date()
    except ValueError:
        return None, None, "Invalid date format provided."

    if start_date > end_date:
        return None, None, "Start Date cannot be after End Date."

    return start_date, end_date, None

import json
import cv2
import numpy as np
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render


def parse_invoice_qr_json(raw_text: str):
    """
    Parses and normalizes decoded QR JSON payload for invoice rendering.
    Returns (normalized_dict, error_message).
    """
    if not raw_text or not str(raw_text).strip():
        return None, "QR code data is empty."

    try:
        payload = json.loads(str(raw_text).strip())
    except json.JSONDecodeError:
        return None, "Invalid QR format: decoded content is not valid JSON."

    if not isinstance(payload, dict):
        return None, "Invalid invoice JSON: expected a JSON object."

    invoice_no = (
        payload.get("invoice_number")
        or payload.get("invoice_no")
        or payload.get("inv_no")
        or payload.get("bill_number")
        or payload.get("id")
    )
    total_amount = (
        payload.get("total_amount")
        or payload.get("grand_total")
        or payload.get("total")
    )

    if not invoice_no and total_amount is None:
        return None, "Incomplete invoice JSON: missing invoice number and total amount."

    customer_raw = payload.get("customer")
    if isinstance(customer_raw, dict):
        customer_data = {
            "name": customer_raw.get("name") or "N/A",
            "phone": customer_raw.get("phone") or "-",
            "email": customer_raw.get("email") or "-",
            "address": customer_raw.get("address") or "-",
        }
    else:
        customer_data = {
            "name": str(customer_raw) if customer_raw else (payload.get("customer_name") or "N/A"),
            "phone": payload.get("customer_phone") or "-",
            "email": payload.get("customer_email") or "-",
            "address": payload.get("customer_address") or "-",
        }

    items_raw = payload.get("items")
    items_list = []
    if isinstance(items_raw, list):
        for entry in items_raw:
            if isinstance(entry, dict):
                items_list.append({
                    "name": entry.get("name") or entry.get("product_name") or "Item",
                    "qty": entry.get("quantity", entry.get("qty", 0)),
                    "rate": entry.get("unit_price", entry.get("rate", entry.get("price", 0))),
                    "discount": entry.get("discount", 0),
                    "gst": entry.get("gst_rate", entry.get("gst", 0)),
                    "amount": entry.get("line_total", entry.get("total", entry.get("amount", 0))),
                })

    normalized = {
        "invoice_number": str(invoice_no) if invoice_no else "N/A",
        "date": payload.get("date") or payload.get("created_at") or "-",
        "currency": payload.get("currency") or "INR (Rs.)",
        "customer": customer_data,
        "items": items_list,
        "subtotal": payload.get("subtotal", 0),
        "discount_amount": payload.get("discount_amount", payload.get("discount", 0)),
        "gst_amount": payload.get("gst_amount", payload.get("gst", 0)),
        "total_amount": total_amount if total_amount is not None else 0,
    }
    return normalized, None

import json
import re
import cv2
import numpy as np
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render


def _parse_products_text(products_str: str):
    """
    Parses strings like 'Bat (x2), Vollyball (x3)' into item dicts.
    """
    items = []
    if not products_str:
        return items

    for part in str(products_str).split(","):
        piece = part.strip()
        if not piece:
            continue
        match = re.match(r"^(.*?)\s*\(\s*x?\s*(\d+)\s*\)$", piece, re.IGNORECASE)
        if match:
            name = match.group(1).strip() or "Item"
            qty = int(match.group(2))
        else:
            name = piece
            qty = 1
        items.append({
            "name": name,
            "qty": qty,
            "rate": "-",
            "discount": "-",
            "gst": "-",
            "amount": "-",
        })
    return items


def parse_invoice_qr_data(raw_text: str):
    """
    Parses decoded QR data (supports both JSON and 'Key: Value' text format).
    Returns (normalized_dict, error_message).
    """
    if not raw_text or not str(raw_text).strip():
        return None, "QR code data is empty."

    text = str(raw_text).strip()

    # 1. Try JSON payload first
    try:
        payload = json.loads(text)
        if isinstance(payload, dict):
            invoice_no = (
                payload.get("invoice_number")
                or payload.get("invoice_no")
                or payload.get("invoice")
                or payload.get("id")
            )
            total_amount = (
                payload.get("total_amount")
                or payload.get("grand_total")
                or payload.get("total_bill")
                or payload.get("total")
            )
            if not invoice_no and total_amount is None:
                return None, "Incomplete invoice JSON: missing invoice number and total bill."

            customer_raw = payload.get("customer")
            customer_name = (
                customer_raw.get("name")
                if isinstance(customer_raw, dict)
                else (customer_raw or payload.get("customer_name") or "N/A")
            )

            items_list = []
            if isinstance(payload.get("items"), list):
                for row in payload["items"]:
                    if isinstance(row, dict):
                        items_list.append({
                            "name": row.get("name") or row.get("product_name") or "Item",
                            "qty": row.get("quantity", row.get("qty", 1)),
                            "rate": row.get("unit_price", row.get("rate", "-")),
                            "discount": row.get("discount", "-"),
                            "gst": row.get("gst_rate", row.get("gst", "-")),
                            "amount": row.get("line_total", row.get("amount", "-")),
                        })
            elif payload.get("products"):
                items_list = _parse_products_text(payload.get("products"))

            return {
                "invoice_number": str(invoice_no) if invoice_no else "N/A",
                "customer_name": str(customer_name),
                "date": str(payload.get("date") or payload.get("created_at") or "-"),
                "items_count": payload.get("items_count", sum(i.get("qty", 0) for i in items_list) if items_list else 0),
                "products_summary": str(payload.get("products") or ", ".join(f"{i['name']} (x{i['qty']})" for i in items_list) or "-"),
                "items": items_list,
                "total_bill": str(total_amount if total_amount is not None else "0.00"),
            }, None
    except json.JSONDecodeError:
        pass

    # 2. Parse line-by-line 'Key: Value' text format
    fields = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            key_norm = re.sub(r"[^a-z0-9]+", "_", k.strip().lower()).strip("_")
            if key_norm:
                fields[key_norm] = v.strip()

    invoice_no = fields.get("invoice") or fields.get("invoice_number") or fields.get("invoice_no")
    customer_name = fields.get("customer") or fields.get("customer_name")
    date_val = fields.get("date")
    items_count = fields.get("items_count") or fields.get("total_qty")
    products_str = fields.get("products") or fields.get("items") or ""
    total_bill = fields.get("total_bill") or fields.get("total_amount") or fields.get("grand_total") or fields.get("total")

    if not invoice_no and not customer_name and not total_bill:
        return None, "Invalid QR format: invoice details could not be recognized."

    items_list = _parse_products_text(products_str)
    if not items_count:
        items_count = sum(item["qty"] for item in items_list) if items_list else 0

    return {
        "invoice_number": invoice_no or "N/A",
        "customer_name": customer_name or "N/A",
        "date": date_val or "-",
        "items_count": items_count,
        "products_summary": products_str or "-",
        "items": items_list,
        "total_bill": total_bill or "0.00",
    }, None


@login_required(login_url='login')
def decode_qr_view(request):
    if request.method == 'POST':
        uploaded_file = request.FILES.get('qr_image')
        if not uploaded_file:
            return JsonResponse(
                {'success': False, 'toast_type': 'error', 'error': 'Please upload a QR code image.'},
                status=400,
            )

        if getattr(uploaded_file, 'size', 0) == 0:
            return JsonResponse(
                {'success': False, 'toast_type': 'error', 'error': 'Uploaded QR image file is empty.'},
                status=400,
            )

        file_bytes = np.frombuffer(uploaded_file.read(), np.uint8)
        img = cv2.imdecode(file_bytes, cv2.IMREAD_COLOR)
        if img is None:
            return JsonResponse(
                {'success': False, 'toast_type': 'error', 'error': 'Invalid or corrupted image file.'},
                status=400,
            )

        detector = cv2.QRCodeDetector()
        data, _, _ = detector.detectAndDecode(img)

        if not data:
            return JsonResponse(
                {'success': False, 'toast_type': 'error', 'error': 'No QR code detected in the image.'},
                status=400,
            )

        parsed_invoice, parse_error = parse_invoice_qr_data(data)
        if parse_error:
            return JsonResponse(
                {'success': False, 'toast_type': 'error', 'error': parse_error, 'qr_data': data},
                status=400,
            )

        return JsonResponse({
            'success': True,
            'toast_type': 'success',
            'message': f"Invoice {parsed_invoice['invoice_number']} decoded and rendered successfully.",
            'qr_data': data,
            'invoice': parsed_invoice,
        })

    return render(request, 'billing_app/qr_decoder.html')
import time


def _generate_invoice_number():
    return f"INV-{time.time_ns()}"

try:
    import cv2
    import numpy as np
except ImportError:
    cv2 = None
    np = None


def read_qr_from_uploaded_file(uploaded_file):
    """
    Uploaded image file se QR code ka text/data decode karke return karta hai.
    Returns: (qr_data: str | None, error_message: str | None)
    """
    if uploaded_file is None:
        return None, "Please upload a QR code image."

    if cv2 is None or np is None:
        return None, "OpenCV (cv2) and numpy are not installed. Run: py -m pip install opencv-python numpy"

    file_bytes = np.frombuffer(uploaded_file.read(), np.uint8)
    if file_bytes.size == 0:
        return None, "Uploaded file is empty."

    img = cv2.imdecode(file_bytes, cv2.IMREAD_COLOR)
    if img is None:
        return None, "Invalid or unsupported image file."

    detector = cv2.QRCodeDetector()
    data, _, _ = detector.detectAndDecode(img)

    if not data:
        return None, "No readable QR code found in the image."

    return data.strip(), None

from io import BytesIO
from PIL import Image, UnidentifiedImageError
try:
    from pyzbar.pyzbar import decode as pyzbar_decode
except Exception:
    pyzbar_decode = None


def read_qr_with_pyzbar(uploaded_file):
    if uploaded_file is None:
        return None, "Please upload a QR code image."

    if pyzbar_decode is None:
        return None, "pyzbar is not installed. Run: py -m pip install pyzbar pillow"

    try:
        image = Image.open(BytesIO(uploaded_file.read()))
        image.load()
    except (UnidentifiedImageError, OSError):
        return None, "Invalid or corrupted image file."

    decoded_objs = pyzbar_decode(image)
    if not decoded_objs:
        return None, "No readable QR code found in the image."

    raw_data = decoded_objs[0].data.decode("utf-8", errors="replace").strip()
    return raw_data, None

from datetime import datetime
from django.contrib import messages


def validate_date_range(request):
    start_raw = (request.GET.get('start_date') or '').strip()
    end_raw = (request.GET.get('end_date') or '').strip()

    if not start_raw or not end_raw:
        return None, None, "Please select both Start Date and End Date."

    try:
        start_date = datetime.strptime(start_raw, '%Y-%m-%d').date()
        end_date = datetime.strptime(end_raw, '%Y-%m-%d').date()
    except ValueError:
        return None, None, "Invalid date format. Use YYYY-MM-DD."

    if start_date > end_date:
        return None, None, "Start Date cannot be greater than End Date."

    return start_date, end_date, None

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

@login_required(login_url='login')
@require_http_methods(['GET', 'POST'])
def qr_decode_endpoint(request):
    if request.method == 'POST':
        uploaded_file = request.FILES.get('qr_image')
        qr_data, error = read_qr_from_uploaded_file(uploaded_file)

        if error:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'toast_type': 'error', 'error': error}, status=400)
            messages.error(request, error)
            return render(request, 'billing_app/qr_decoder.html')

        parsed_invoice, parse_error = parse_invoice_qr_data(qr_data)
        if parse_error:
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse(
                    {
                        'success': False,
                        'toast_type': 'error',
                        'error': parse_error,
                        'qr_data': qr_data,
                    },
                    status=400,
                )
            messages.error(request, parse_error)
            return render(request, 'billing_app/qr_decoder.html', {'qr_data': qr_data})

        success_msg = f"Invoice {parsed_invoice['invoice_number']} decoded and rendered successfully."

        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({
                'success': True,
                'toast_type': 'success',
                'message': success_msg,
                'qr_data': qr_data,
                'invoice': parsed_invoice,
            })

        messages.success(request, success_msg)
        return render(
            request,
            'billing_app/qr_decoder.html',
            {
                'qr_data': qr_data,
                'invoice': parsed_invoice,
            },
        )

    return render(request, 'billing_app/qr_decoder.html')


from io import BytesIO
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.template.loader import get_template
from xhtml2pdf import pisa

from .models import Invoice


def _build_invoice_context(request, invoice_id):
    invoice = get_object_or_404(
        Invoice.objects.select_related('customer', 'distributor').prefetch_related('items__product'),
        pk=invoice_id,
        distributor=request.user,
    )
    items = list(invoice.items.all())
    total_qty = sum(item.quantity for item in items)

    return {
        'invoice': invoice,
        'customer': invoice.customer,
        'distributor': invoice.distributor,
        'items': items,
        'total_qty': total_qty,
        'product_count': total_qty,
    }



@login_required
def invoice_pdf_view(request, invoice_id):
    context = _build_invoice_context(request, invoice_id)
    template = get_template('billing/invoice_pdf.html')
    html = template.render(context)

    result = BytesIO()
    pdf = pisa.pisaDocument(BytesIO(html.encode('UTF-8')), result)

    if not pdf.err:
        disposition = 'attachment' if request.GET.get('download') == '1' else 'inline'
        response = HttpResponse(result.getvalue(), content_type='application/pdf')
        response['Content-Disposition'] = f'{disposition}; filename="invoice_{context["invoice"].id}.pdf"'
        return response

    return HttpResponse("Error generating PDF", status=500)

import base64
from pathlib import Path
from django.conf import settings


import base64
from pathlib import Path
from urllib.request import Request, urlopen
from django.conf import settings

VYAPAR_SETU_LOGO_URL = (
    "https://lookaside.fbsbx.com/lookaside/crawler/instagram/vyapar_setu_/profile_pic.jpg"
)


def _get_logo_base64():
    # 1. Try fetching directly from the provided URL
    try:
        req = Request(
            VYAPAR_SETU_LOGO_URL,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urlopen(req, timeout=5) as resp:
            data = resp.read()
            if data:
                return base64.b64encode(data).decode("utf-8")
    except Exception:
        pass

    # 2. Fallback to local file if saved in static/images
    local_path = (
        Path(settings.BASE_DIR)
        / "billing_app"
        / "static"
        / "billing_app"
        / "images"
        / "vyapar_setu_logo.jpg"
    )
    if local_path.exists():
        return base64.b64encode(local_path.read_bytes()).decode("utf-8")

    return ""

import json
from django.contrib import messages
from django.shortcuts import render


def parse_qr_payload(raw_text: str):
    """
    Safely parses decoded QR text.
    Supports JSON payloads first, and falls back to plain text / key=value lines.
    """
    if not raw_text or not raw_text.strip():
        return None, "QR code data is empty."

    cleaned = raw_text.strip()

    # 1. Try JSON format
    try:
        data = json.loads(cleaned)
        if isinstance(data, dict):
            return data, None
        return {"raw_value": data}, None
    except json.JSONDecodeError:
        pass

    # 2. Fallback: parse simple "key: value" or "key=value" lines if present
    parsed = {}
    for line in cleaned.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            parsed[k.strip().lower().replace(" ", "_")] = v.strip()
        elif "=" in line:
            k, v = line.split("=", 1)
            parsed[k.strip().lower().replace(" ", "_")] = v.strip()

    if parsed:
        return parsed, None

    # 3. Plain text fallback
    return {"raw_text": cleaned}, None


def decode_qr_image_bytes(file_obj):
    """
    Placeholder for your QR decoder (e.g. pyzbar / OpenCV).
    Returns (decoded_str, error_msg).
    """
    if not file_obj:
        return None, "Please upload a QR code image."

    if getattr(file_obj, "size", 0) == 0:
        return None, "Uploaded file is empty. Please choose a valid image."

    # Example using OpenCV + WeChatQRCode / QRCodeDetector if installed:
    # import cv2, numpy as np
    # arr = np.frombuffer(file_obj.read(), np.uint8)
    # img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    # if img is None:
    #     return None, "Invalid or corrupted image file."
    # detector = cv2.QRCodeDetector()
    # data, _, _ = detector.detectAndDecode(img)
    # if not data:
    #     return None, "No readable QR code found in the uploaded image."
    # return data, None

    return None, "QR decoder not connected yet."


def scan_qr_view(request):
    parsed_invoice = None
    raw_decoded = ""

    if request.method == "POST":
        uploaded_qr = request.FILES.get("qr_image")
        decoded_text, decode_err = decode_qr_image_bytes(uploaded_qr)

        if decode_err:
            messages.error(request, decode_err)
        else:
            raw_decoded = decoded_text
            parsed_data, parse_err = parse_qr_payload(decoded_text)
            if parse_err:
                messages.error(request, parse_err)
            else:
                parsed_invoice = parsed_data
                messages.success(request, "QR code scanned and invoice details loaded successfully.")

    return render(
        request,
        "billing_app/scan_qr.html",
        {
            "parsed_invoice": parsed_invoice,
            "raw_decoded": raw_decoded,
        },
    )

import json
from django.contrib import messages
from django.shortcuts import render


def parse_invoice_qr_json(raw_text: str):
    """
    Parses and validates decoded QR JSON string.
    Returns (normalized_invoice_dict, error_message).
    """
    if not raw_text or not raw_text.strip():
        return None, "QR code data is empty."

    try:
        data = json.loads(raw_text.strip())
    except json.JSONDecodeError:
        return None, "Invalid QR format: decoded content is not valid JSON."

    if not isinstance(data, dict):
        return None, "Invalid invoice QR payload: expected a JSON object."

    # Normalize common key variations safely
    invoice_no = (
        data.get("invoice_number")
        or data.get("invoice_no")
        or data.get("inv_no")
        or data.get("id")
    )
    total_amount = (
        data.get("total_amount")
        or data.get("grand_total")
        or data.get("total")
    )

    if not invoice_no and total_amount is None:
        return None, "QR JSON is missing core invoice details (invoice number / total amount)."

    customer_raw = data.get("customer")
    if isinstance(customer_raw, dict):
        customer_info = {
            "name": customer_raw.get("name") or "N/A",
            "phone": customer_raw.get("phone") or "-",
            "email": customer_raw.get("email") or "-",
            "address": customer_raw.get("address") or "-",
        }
    else:
        customer_info = {
            "name": str(customer_raw) if customer_raw else (data.get("customer_name") or "N/A"),
            "phone": data.get("customer_phone") or "-",
            "email": data.get("customer_email") or "-",
            "address": data.get("customer_address") or "-",
        }

    items_raw = data.get("items")
    items_list = []
    if isinstance(items_raw, list):
        for row in items_raw:
            if isinstance(row, dict):
                qty = row.get("quantity", row.get("qty", 0))
                rate = row.get("unit_price", row.get("rate", row.get("price", 0)))
                amount = row.get("line_total", row.get("total", row.get("amount", 0)))
                items_list.append({
                    "name": row.get("name") or row.get("product_name") or "Item",
                    "qty": qty,
                    "rate": rate,
                    "discount": row.get("discount", 0),
                    "gst": row.get("gst_rate", row.get("gst", 0)),
                    "amount": amount,
                })

    normalized = {
        "invoice_number": str(invoice_no) if invoice_no else "N/A",
        "date": data.get("date") or data.get("created_at") or "-",
        "currency": data.get("currency") or "INR (Rs.)",
        "customer": customer_info,
        "items": items_list,
        "subtotal": data.get("subtotal", 0),
        "discount_amount": data.get("discount_amount", data.get("discount", 0)),
        "gst_amount": data.get("gst_amount", data.get("gst", 0)),
        "total_amount": total_amount if total_amount is not None else 0,
    }
    return normalized, None


def scan_qr_view(request):
    invoice_data = None
    raw_json_preview = ""

    if request.method == "POST":
        uploaded_file = request.FILES.get("qr_image")
        decoded_text, decode_error = decode_qr_image(uploaded_file)  # aapka existing decoder function

        if decode_error:
            messages.error(request, decode_error)
        else:
            raw_json_preview = decoded_text
            parsed, parse_error = parse_invoice_qr_json(decoded_text)
            if parse_error:
                messages.error(request, parse_error)
            else:
                invoice_data = parsed
                messages.success(
                    request,
                    f"Invoice #{invoice_data['invoice_number']} decoded and loaded successfully."
                )

    return render(
        request,
        "billing_app/scan_qr.html",
        {
            "invoice_data": invoice_data,
            "raw_json_preview": raw_json_preview,
        },
    )

import json
import re

def _extract_numeric_amount(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^0-9.]", "", str(val))
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _parse_products_text(products_str: str, total_bill_raw=None):
    items = []
    if not products_str:
        return items

    for part in str(products_str).split(","):
        piece = part.strip()
        if not piece:
            continue
        match = re.match(r"^(.*?)\s*\(\s*x?\s*(\d+)\s*\)$", piece, re.IGNORECASE)
        if match:
            name = match.group(1).strip() or "Item"
            qty = int(match.group(2))
        else:
            name = piece
            qty = 1
        items.append({
            "name": name,
            "qty": qty,
            "rate": "-",
            "discount": "-",
            "gst": "-",
            "amount": "-",
        })

    total_num = _extract_numeric_amount(total_bill_raw)
    if len(items) == 1 and total_num is not None and items[0]["qty"] > 0:
        qty = items[0]["qty"]
        unit_rate = round(total_num / qty, 2)
        items[0]["rate"] = f"{unit_rate:.2f}"
        items[0]["amount"] = f"{total_num:.2f}"

    return items