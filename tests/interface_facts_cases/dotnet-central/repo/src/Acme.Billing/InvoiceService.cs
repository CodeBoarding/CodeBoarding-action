using System;
using System.Collections.Generic;
using Newtonsoft.Json;
using Acme.Orders.Client;
using Acme.Billing.Invoices;

namespace Acme.Billing
{
    using Polly;

    public class InvoiceService
    {
        // using Fake.LineComment;
        /* using Fake.BlockComment; */
        private const string S = "using Fake.InString;";
        private const string V = @"using Fake.Verbatim;";

        public void Run()
        {
            using (var stream = new System.IO.MemoryStream())
            {
            }
            using var reader = new System.IO.StringReader(S);
        }
    }
}
