using System;
using System.Configuration;
using System.Data.SqlClient;
using System.IO;
using System.Net;
using System.Web.Http;
using NLog;

namespace LegacyBilling.Controllers
{
    [RoutePrefix("api/invoices")]
    public class InvoiceController : ApiController
    {
        private static readonly Logger Log = LogManager.GetCurrentClassLogger();

        [HttpGet]
        [Route("{id}")]
        public IHttpActionResult Get(int id)
        {
            using (var db = new SqlConnection(ConfigurationManager.ConnectionStrings["Billing"].ConnectionString))
            using (var command = new SqlCommand("SELECT id, total FROM invoices WHERE id = @id", db))
            {
                command.Parameters.AddWithValue("@id", id);
                db.Open();
                return Ok(command.ExecuteScalar());
            }
        }

        [HttpPost]
        [Route("{id}/settle")]
        public IHttpActionResult Settle(int id)
        {
            var url = ConfigurationManager.AppSettings["PaymentUrl"] + "/api/pay";
            var request = (HttpWebRequest)WebRequest.Create(url);
            request.Method = "POST";
            try
            {
                using (var response = request.GetResponse())
                using (var reader = new StreamReader(response.GetResponseStream()))
                {
                    return Ok(reader.ReadToEnd());
                }
            }
            catch (Exception ex)
            {
                return Ok("pending");
            }
        }

        [HttpPost]
        [Route("{id}/archive")]
        public IHttpActionResult Archive(int id)
        {
            try
            {
                File.Move(id + ".pdf", "archive/" + id + ".pdf");
                return Ok();
            }
            catch (Exception ex)
            {
                Log.Error(ex, "archive failed");
                return InternalServerError();
            }
        }
    }
}
