package org.beni.home.remote;
import java.net.*;
import java.security.MessageDigest;
import java.security.cert.X509Certificate;
import javax.net.ssl.*;

/** Pin the household gateway certificate; retain normal hostname verification. */
public final class PinnedConnection {
    public static HttpURLConnection open(String address,int timeout,String token)throws Exception{
        URL url=new URL(address);
        if(!url.getProtocol().equals("https")&&!(url.getProtocol().equals("http")&&url.getHost().equals("127.0.0.1")))throw new Exception("不允许明文家庭网络连接");
        HttpURLConnection connection=(HttpURLConnection)url.openConnection();
        if(connection instanceof HttpsURLConnection){
            SSLContext ssl=SSLContext.getInstance("TLS");
            ssl.init(null,new TrustManager[]{new X509TrustManager(){
                public X509Certificate[] getAcceptedIssuers(){return new X509Certificate[0];}
                public void checkClientTrusted(X509Certificate[] chain,String auth)throws java.security.cert.CertificateException{throw new java.security.cert.CertificateException();}
                public void checkServerTrusted(X509Certificate[] chain,String auth)throws java.security.cert.CertificateException{
                    try{chain[0].checkValidity();byte[] digest=MessageDigest.getInstance("SHA-256").digest(chain[0].getEncoded());StringBuilder hex=new StringBuilder();for(byte b:digest)hex.append(String.format("%02x",b&255));if(!hex.toString().equals(BuildConfig.CERT_SHA256))throw new Exception();}
                    catch(Exception error){throw new java.security.cert.CertificateException("家庭服务器证书不匹配");}
                }
            }},null);
            ((HttpsURLConnection)connection).setSSLSocketFactory(ssl.getSocketFactory());
        }
        connection.setConnectTimeout(timeout);connection.setReadTimeout(timeout);connection.setInstanceFollowRedirects(false);
        if(token!=null&&!token.isEmpty())connection.setRequestProperty("Authorization","Bearer "+token);
        return connection;
    }
}
