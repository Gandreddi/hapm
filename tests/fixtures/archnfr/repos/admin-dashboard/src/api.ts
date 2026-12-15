import axios from 'axios';

const ORDERS_URL = 'http://order-service:8080';
const BILLING_URL = 'http://legacy-billing';

const client = axios.create({ timeout: 4000 });

export async function listOrders() {
  const response = await client.get(`${ORDERS_URL}/api/orders`);
  return response.data;
}

export async function getInvoice(id: number) {
  const response = await fetch(`${BILLING_URL}/api/invoices/${id}`);
  return response.json();
}

export async function settleInvoice(id: number) {
  try {
    await fetch(`${BILLING_URL}/api/invoices/${id}/settle`, { method: 'POST', signal: AbortSignal.timeout(5000) });
  } catch {}
}
