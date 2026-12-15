namespace OrderService.Clients;

public class PaymentClient
{
    private readonly HttpClient _http;

    public PaymentClient(HttpClient http) => _http = http;

    public async Task Pay(int orderId, decimal amount)
    {
        var response = await _http.PostAsJsonAsync("/api/pay", new { orderId, amount });
        response.EnsureSuccessStatusCode();
    }
}
