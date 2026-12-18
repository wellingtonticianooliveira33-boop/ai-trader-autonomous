# AI TRADER AUTONOMOUS — versão 1.0

Protótipo mobile-first de análise de mercado e paper trading. **Não envia ordens reais.**

## O que já funciona
- Coleta candles públicos de BTCUSDT, ETHUSDT e SOLUSDT pela API pública da Binance.
- Calcula EMA 9, EMA 21, RSI 14 e ATR 14.
- Gera sinal experimental de COMPRA, VENDA ou AGUARDAR.
- Simula entradas, stop loss e take profit.
- Exibe patrimônio virtual, posições e histórico.
- Botões Iniciar, Parar e Reiniciar.

## Limitações importantes
- A análise roda enquanto a página do painel está aberta e faz ciclos a cada 15 segundos.
- O estado é mantido em memória. Reinícios/deploys no Render podem apagar saldo, posições e histórico.
- O plano gratuito pode suspender o serviço após inatividade.
- Dados públicos podem falhar, atrasar ou ser limitados.
- A estratégia é apenas um exemplo técnico, não foi validada como lucrativa.
- Não há integração com corretora nem execução de dinheiro real nesta versão.

## Rodar localmente
```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```
Abra http://127.0.0.1:5000

## Publicar no Render pelo celular
1. Extraia o ZIP no celular ou computador.
2. Crie um repositório GitHub e envie os arquivos mantendo a pasta `templates`.
3. No Render, escolha **New + > Web Service** e conecte o repositório.
4. Configure:
   - Runtime: Python
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `gunicorn app:app`
   - Instance Type: Free
5. Publique e abra a URL fornecida pelo Render no navegador do celular.

O arquivo `render.yaml` também contém a configuração de infraestrutura como código.

## Próximas etapas sugeridas
1. Persistência confiável (banco de dados).
2. Backtest com taxas, spread e slippage.
3. Testes de robustez fora da amostra.
4. Mais ativos e mercados, com adaptadores específicos.
5. Só depois avaliar integração com API oficial de corretora e paper trading da corretora.
