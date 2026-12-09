import type { Metadata } from "next";

import { CustomerImportDocs } from "@/components/docs/CustomerImportDocs";

export const metadata: Metadata = {
  title: "Customer Import API | Payment Follow-up Agent",
  description:
    "How to send your customers and pending invoices to the Payment Follow-up Agent API.",
};

// Public page for partners (no sign-in, no sidebar).
export default function CustomerImportDocsPage() {
  return <CustomerImportDocs standalone />;
}
