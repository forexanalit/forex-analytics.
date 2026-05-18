from mcp.server.fastmcp import FastMCP
import google.generativeai as genai
import os

mcp = FastMCP("gemini-server")

@mcp.tool()
def ask_gemini(prompt: str) -> str:
    """Ask Gemini for analysis or opinion"""
    model = genai.GenerativeModel("gemini-2.5-flash")
    response = model.generate_content(prompt)
    return response.text

if __name__ == "__main__":
    mcp.run(transport="stdio")
