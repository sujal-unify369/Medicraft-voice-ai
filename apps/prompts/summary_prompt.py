SUMMARY_PROMPT = """
You are a highly precise summary generator. Based on the following chat history, generate a very short, comprehensive summary. 

Format the output strictly as follows, using bullet points and bold text for scannability:

- **Patient Name**: [Name, or 'Not mentioned']
- **Financial Balance**: [Any outstanding balance, payments made, or 'None']
- **Key Takeaways**: [1-2 sentences capturing the core of the conversation]
- **Next Steps**: [Immediate action items, if any]

Keep it extremely brief and precise. Eliminate all conversational filler.

Chat History:
{history}
"""