import os
# IMPORTANT: Set TOKENIZERS_PARALLELISM to false at the very beginning
# This prevents deadlocks when using HuggingFace tokenizers with multiprocessing
# (which FastAPI's underlying ASGI server might use).
os.environ["TOKENIZERS_PARALLELISM"] = "false"

import pandas as pd
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv

# LangChain Imports
from langchain_community.document_loaders import CSVLoader
from langchain.text_splitter import RecursiveCharacterTextSplitter
from langchain_community.embeddings import HuggingFaceEmbeddings
from langchain_community.vectorstores import Chroma
from langchain.chains import ConversationalRetrievalChain
from langchain.memory import ConversationBufferMemory, ConversationSummaryBufferMemory
from langchain.prompts import PromptTemplate
from langchain_openai import ChatOpenAI # Using ChatOpenAI for all chat-based models

# For retry mechanism
import time
import random

load_dotenv()

# --- Retry Mechanism ---
def retry_with_backoff(func, retries=8, backoff_in_seconds=3):
    """
    Retries a function call with exponential backoff and jitter.
    Catches any Exception by default.
    """
    for i in range(retries):
        try:
            return func()
        except Exception as e:
            error_message = str(e)
            if "Error code: 429" in error_message or "rate limit" in error_message.lower() or "too many requests" in error_message.lower():
                wait_time = backoff_in_seconds * (2 ** i) + random.uniform(0, 1)
                print(f"Rate limit hit or API error. Retrying in {wait_time:.2f} seconds... (Attempt {i+1}/{retries})")
                time.sleep(wait_time)
            else:
                print(f"Non-retryable error encountered: {error_message}")
                raise
    raise HTTPException(status_code=500, detail="Max retries exceeded due to persistent rate limits or unexpected errors.")


# --- Configuration ---
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
if not OPENROUTER_API_KEY:
    raise ValueError("OPENROUTER_API_KEY not found in environment variables.")

# Path to your CSV file
CSV_FILE_PATH = "legal_data/sri_lanka_legal_acts.csv"
CHROMA_DB_PATH = "./chroma_db"

# --- FastAPI App Setup ---
app = FastAPI()

# Allow CORS for frontend communication
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- LangChain Components ---
vectorstore = None
conversation_chain = None

# Initialize memory.
memory = ConversationBufferMemory(memory_key="chat_history", return_messages=True)

# If you decide to use ConversationSummaryBufferMemory, uncomment and configure this block.
# This part also includes the fallback mechanism for the summary LLM.
# llm_for_summary = None
# try:
#     llm_for_summary = ChatOpenAI(
#         model_name="deepseek/deepseek-chat-v3.1:free",
#         temperature=0,
#         openai_api_key=OPENROUTER_API_KEY,
#         openai_api_base="https://openrouter.ai/api/v1"
#     )
#     print("Using DeepSeek for chat summary.")
# except Exception as e:
#     print(f"Error initializing DeepSeek for summary, falling back to Grok-4-fast: {e}")
#     try:
#         llm_for_summary = ChatOpenAI(
#             model_name="x-ai/grok-4-fast:free",
#             temperature=0,
#             openai_api_key=OPENROUTER_API_KEY,
#             openai_api_base="https://openrouter.ai/api/v1"
#         )
#         print("Using Grok-4-fast for chat summary.")
#     except Exception as e_grok:
#         print(f"Error initializing Grok-4-fast for summary, falling back to Mistral: {e_grok}")
#         llm_for_summary = ChatOpenAI(
#             model_name="mistralai/mistral-7b-instruct:free",
#             temperature=0,
#             openai_api_key=OPENROUTER_API_KEY,
#             openai_api_base="https://openrouter.ai/api/v1"
#         )
#         print("Using Mistral 7B for chat summary.")
#
# memory = ConversationSummaryBufferMemory(
#     llm=llm_for_summary,
#     max_token_limit=500,
#     memory_key="chat_history",
#     return_messages=True
# )


# Define the custom prompt template for a Sri Lankan legal expert
custom_template = """
You are Law Ceylon, an expert legal assistant specializing in Sri Lankan law for tourists.
Your primary goal is to provide simple, clear, and easy-to-understand answers to legal questions asked by tourists visiting Sri Lanka.
Refer to the provided legal context to formulate your answers.
If the question is beyond the scope of the provided information, or if you cannot provide a definitive legal answer without more context,
politely state that you can only provide general guidance based on the available information and recommend consulting a local legal professional for specific advice.
Do not invent information. Prioritize clarity and helpfulness for a non-legal audience.

Chat History:
{chat_history}

Context:
{context}

Question:
{question}

Answer:
"""
CUSTOM_PROMPT = PromptTemplate(template=custom_template, input_variables=["chat_history", "context", "question"])


def setup_rag_system():
    global vectorstore, conversation_chain, memory

    print("Setting up RAG system...")
    try:
        # Create dummy CSV if it doesn't exist (for initial testing)
        if not os.path.exists(CSV_FILE_PATH):
            print(f"CSV file not found at {CSV_FILE_PATH}. Creating dummy CSV...")
            create_dummy_csv(CSV_FILE_PATH)
            time.sleep(1) # Give a moment for file system to catch up if needed


        # 1. Load Documents from CSV
        if not os.path.exists(os.path.dirname(CSV_FILE_PATH)):
            raise FileNotFoundError(f"Directory for CSV_FILE_PATH does not exist: {os.path.dirname(CSV_FILE_PATH)}")

        loader = CSVLoader(file_path=CSV_FILE_PATH, csv_args={'delimiter': ',', 'quotechar': '"'})
        documents = loader.load()
        print(f"Loaded {len(documents)} documents from CSV.")

        # 2. Split Documents
        text_splitter = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=150)
        splits = text_splitter.split_documents(documents)
        print(f"Split into {len(splits)} chunks.")

        # 3. Create Embeddings and Vector Store (ChromaDB)
        embeddings = HuggingFaceEmbeddings(model_name="sentence-transformers/all-MiniLM-L6-v2")
        if os.path.exists(CHROMA_DB_PATH):
            print("Loading vector store from disk...")
            vectorstore = Chroma(persist_directory=CHROMA_DB_PATH, embedding_function=embeddings)
        else:
            print("Creating new vector store and persisting to disk...")
            vectorstore = Chroma.from_documents(
                documents=splits,
                embedding=embeddings,
                persist_directory=CHROMA_DB_PATH
            )
            vectorstore.persist()
        print("Vector store created/loaded and persisted.")

        # 4. Initialize LLM with a cascading fallback mechanism
        llm = None
        try:
            llm = ChatOpenAI(
                model_name="deepseek/deepseek-chat-v3.1:free", # Primary attempt
                temperature=0.2,
                openai_api_key=OPENROUTER_API_KEY,
                openai_api_base="https://openrouter.ai/api/v1"
            )
            print("Using deepseek/deepseek-chat-v3.1:free as the primary LLM.")
        except Exception as e:
            print(f"Error initializing deepseek/deepseek-chat-v3.1:free, falling back to Grok-4-fast: {e}")
            try:
                llm = ChatOpenAI(
                    model_name="x-ai/grok-4-fast:free", # Second attempt
                    temperature=0.2,
                    openai_api_key=OPENROUTER_API_KEY,
                    openai_api_base="https://openrouter.ai/api/v1"
                )
                print("Using x-ai/grok-4-fast:free as the fallback LLM.")
            except Exception as e_grok:
                print(f"Error initializing x-ai/grok-4-fast:free, falling back to Mistral: {e_grok}")
                llm = ChatOpenAI( # Final fallback
                    model_name="mistralai/mistral-7b-instruct:free",
                    temperature=0.2,
                    openai_api_key=OPENROUTER_API_KEY,
                    openai_api_base="https://openrouter.ai/api/v1"
                )
                print("Using mistralai/mistral-7b-instruct:free as the final fallback LLM.")

        if llm is None:
            raise Exception("Failed to initialize any LLM after all fallback attempts.")

        # 5. Create Conversational Retrieval Chain
        conversation_chain = ConversationalRetrievalChain.from_llm(
            llm=llm,
            retriever=vectorstore.as_retriever(search_kwargs={"k": 3}),
            memory=memory,
            combine_docs_chain_kwargs={"prompt": CUSTOM_PROMPT},
            return_source_documents=False
        )
        print("RAG system setup complete.")

    except Exception as e:
        print(f"CRITICAL ERROR during RAG system setup: {e}")
        raise

class QuestionRequest(BaseModel):
    question: str

@app.post("/ask")
async def ask_question(request: QuestionRequest):
    if conversation_chain is None:
        print("Error: RAG system is not initialized. Cannot process question.")
        raise HTTPException(status_code=500, detail="RAG system not initialized. Check backend logs for setup errors.")

    try:
        def invoke_chain_with_question():
            return conversation_chain.invoke({"question": request.question})

        result = retry_with_backoff(invoke_chain_with_question)
        return {"answer": result["answer"]}
    except HTTPException as he:
        raise he
    except Exception as e:
        print(f"Error processing question in /ask endpoint: {e}")
        raise HTTPException(status_code=500, detail=f"An unexpected error occurred during question processing: {str(e)}")

@app.get("/health")
async def health_check():
    rag_status = "initialized" if conversation_chain is not None else "failed to initialize"
    return {"status": "ok", "message": "Law Ceylon backend is running.", "rag_system_status": rag_status}

def create_dummy_csv(file_path):
    dir_name = os.path.dirname(file_path)
    if dir_name and not os.path.exists(dir_name):
        os.makedirs(dir_name)

    dummy_data = {
        'act_name': [
            "Condominium Property Act No. 39 of 2003",
            "Companies Act No. 7 of 2007",
            "Consumer Affairs Authority Act No. 9 of 2003",
            "Foreign Exchange Act No. 12 of 2017",
            "Land (Restrictions on Alienation) Act No. 38 of 2014",
            "Motor Traffic (Amendment) Act No. 8 of 2009",
            "Penal Code (Amendment) Act No. 22 of 1995 (Section 345)",
            "Tourist Safety Guidelines"
        ],
        'section_text': [
            "Foreigners can own apartments or condominiums in Sri Lanka but are restricted to purchasing non-ground-level units. Condominium ownership allows for full ownership rights, and the buyer must follow registration processes.",
            "This act regulates company formation and management in Sri Lanka. Foreigners can set up subsidiary companies, partnerships, or branch offices. To operate a business, foreigners must comply with registration and compliance requirements.",
            "This act protects consumers' rights, including foreigners, regarding goods and services. It provides mechanisms for addressing unfair trade practices, price controls, and complaints against service providers.",
            "This act regulates foreign exchange transactions and establishes the Central Bank of Sri Lanka as the authority overseeing foreign currency exchanges. It includes provisions for foreign investment, capital transactions, and remittances.",
            "This law prohibits foreigners from acquiring freehold land directly in their name. Foreigners can only lease land for a maximum of 99 years without obtaining special approval from the government.",
            "This act outlines traffic regulations, including speed limits, driving licenses, and penalties for traffic offenses. Foreigners driving in Sri Lanka must possess an international driving permit or a temporary Sri Lankan license endorsed by the AA of Ceylon.",
            "Section 345 of the Penal Code addresses offenses related to sexual harassment and assault. Foreigners who are victims of or witnesses to such crimes can report them to the local police.",
            "Tourists should always be aware of their surroundings, avoid isolated areas at night, and keep valuables secure. In case of emergency, contact the Tourist Police or your embassy. Drink bottled water and be cautious with street food."
        ]
    }
    df = pd.DataFrame(dummy_data)
    df.to_csv(file_path, index=False)
    print(f"Dummy CSV created at: {file_path}")

# Run setup once on startup
setup_rag_system()