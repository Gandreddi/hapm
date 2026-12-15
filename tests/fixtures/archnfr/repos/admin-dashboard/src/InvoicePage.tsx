import { useEffect, useState } from 'react';
import { getInvoice } from './api';

export function InvoicePage({ id }: { id: number }) {
  const [total, setTotal] = useState<number | null>(null);
  useEffect(() => {
    getInvoice(id).then(setTotal).catch(() => setTotal(null));
  }, [id]);
  return <p>{total ?? 'Not available'}</p>;
}
