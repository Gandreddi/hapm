using Microsoft.Extensions.Logging;

namespace OrderService.Clients;

public class StockClient
{
    private readonly HttpClient _http;
    private readonly ILogger<StockClient> _log;

    public StockClient(HttpClient http, ILogger<StockClient> log)
    {
        _http = http;
        _log = log;
    }

    public async Task<bool> Reserve(string sku, int quantity)
    {
        for (var attempt = 0; attempt < 3; attempt++)
        {
            try
            {
                var response = await _http.PostAsJsonAsync($"/stock/{sku}/reservations", new { quantity });
                return response.IsSuccessStatusCode;
            }
            catch (HttpRequestException ex)
            {
                _log.LogWarning(ex, "reserve failed, attempt {Attempt}", attempt);
            }
        }
        return false;
    }
}
