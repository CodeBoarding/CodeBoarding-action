namespace Acme.Legacy
{
    using System;
    using Newtonsoft.Json;
    using Acme.Orders.Client.Models;
    using log4net;

    internal static class Program
    {
        private static void Main()
        {
            Console.WriteLine(JsonConvert.SerializeObject(new { using_ = 1 }));
        }
    }
}

namespace Acme.Legacy.Extensions
{
    public static class StringExtensions { }
}
