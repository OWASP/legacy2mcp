/* Helper procedure that sends an outbound HTTP shipment notice and SMTP email. */
USING OpenEdge.Net.HTTP.ClientBuilder.
USING OpenEdge.Net.HTTP.RequestBuilder.
USING OpenEdge.Net.URI.

DEFINE INPUT PARAMETER pcOrderNum AS CHARACTER NO-UNDO.
DEFINE VARIABLE oRequest AS OpenEdge.Net.HTTP.IHttpRequest NO-UNDO.

oRequest = RequestBuilder:POST(URI:Parse("https://carrier.example.com/ship")):Request.
ClientBuilder:Build():Client:Execute(oRequest).

RUN utils/smtpmail.p (pcOrderNum, "ops@example.com").
